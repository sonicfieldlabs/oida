"""Shared upload, audio normalization, SSE broadcaster, and segment helpers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from fastapi import HTTPException, UploadFile
except ModuleNotFoundError:  # pragma: no cover - exercised only without deps
    HTTPException = RuntimeError  # type: ignore[assignment]
    UploadFile = Any  # type: ignore[assignment,misc]

from oida.config import uploads_dir
from oida.contracts import (
    AudioSegment,
    AudioSourceDescriptor,
    PrivacyMode,
    RawAudioPolicy,
    SourceType,
    audio_segment_from_path,
    source_for_path,
)
from oida.routes.models import ListenEventRequest


MAX_UPLOAD_BYTES = 1024 * 1024 * 1024  # 1 GiB cap on a single upload/ingest body
_LOOPBACK_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}
LOGGER = logging.getLogger(__name__)


def iter_routes(routes):
    """Yield route objects with `.path`, descending through FastAPI included routers."""
    for route in routes:
        effective = getattr(route, "effective_route_contexts", None)
        if callable(effective):
            yield from effective()
            continue
        original_router = getattr(route, "original_router", None)
        if original_router is not None and hasattr(original_router, "routes"):
            yield from iter_routes(original_router.routes)
            continue
        yield route


class _UploadTooLargeError(Exception):
    pass


def _chunk_overlap(config) -> float:
    desired = 15.0 if config.moss_chunk_seconds >= 300 else 5.0
    return min(desired, config.moss_chunk_seconds / 2)


class EventBroadcaster:
    """Minimal SSE fan-out so every surface (dashboard, mac app, floating
    listener) mirrors one daemon state without polling storms. Sync endpoint
    handlers run in worker threads, so publish() hops onto the event loop."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._clients: set[asyncio.Queue] = set()
        self._lock = threading.Lock()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def publish(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        message = {"type": event_type, "at": datetime.now(timezone.utc).isoformat()}
        if payload is not None:
            message["data"] = payload
        try:
            data = f"data: {json.dumps(message, default=str)}\n\n"
        except (TypeError, ValueError):
            return
        loop = self._loop
        if loop is None:
            return
        with self._lock:
            clients = list(self._clients)
        for client in clients:
            try:
                loop.call_soon_threadsafe(self._offer, client, data)
            except RuntimeError:
                return

    @staticmethod
    def _offer(client: asyncio.Queue, data: str) -> None:
        try:
            client.put_nowait(data)
        except asyncio.QueueFull:
            pass

    async def stream(self):
        client: asyncio.Queue = asyncio.Queue(maxsize=256)
        with self._lock:
            self._clients.add(client)
        try:
            yield "retry: 2000\n\n"
            while True:
                try:
                    item = await asyncio.wait_for(client.get(), timeout=25.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield item
        finally:
            with self._lock:
                self._clients.discard(client)


def _hostname_only(value: str) -> str:
    candidate = value.strip().lower()
    if "://" in candidate:
        candidate = candidate.split("://", 1)[1]
    candidate = candidate.split("/", 1)[0]
    if candidate.startswith("[") and "]" in candidate:  # IPv6 literal, e.g. [::1]:8765
        return candidate[1 : candidate.index("]")]
    if candidate.count(":") == 1:  # host:port
        candidate = candidate.split(":", 1)[0]
    return candidate


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON numeric constant is not allowed: {value}")


def scan_moss_models(weights_dir: Path, configured=()) -> list[dict[str, object]]:
    """List locally available MOSS checkpoints (weights/<name> with a config.json)."""
    models: list[dict[str, object]] = []
    candidates = list(sorted(weights_dir.iterdir())) if weights_dir.is_dir() else []
    candidates.extend(Path(value).expanduser() for value in configured if value)
    seen = set()
    for candidate in candidates[:128]:
        if not candidate.is_dir() or not (candidate / "config.json").exists():
            continue
        candidate = candidate.resolve()
        if candidate in seen:
            continue
        seen.add(candidate)
        size_bytes = 0
        for file in candidate.glob("*.safetensors"):
            try:
                size_bytes += file.stat().st_size
            except OSError:
                continue
        kind_hint = "thinking" if "thinking" in candidate.name.lower() else "instruct"
        description = (
            "Reasoning listener: slower, thinks before answering. Best for QA, music analysis, and deep routes."
            if kind_hint == "thinking"
            else "Perception listener: fast captions, transcripts, and event timelines. The default ear."
        )
        models.append(
            {
                "name": candidate.name,
                "path": str(candidate),
                "selector": "local:" + hashlib.sha256(str(candidate).encode()).hexdigest()[:24],
                "size_gb": round(size_bytes / 1_073_741_824, 2) if size_bytes else None,
                "kind_hint": kind_hint,
                "description": description,
            }
        )
    return models



def pass_limits(req):
    """The bounds a listening request names for its model passes, or None when it names none."""
    ceiling = getattr(req, "max_new_tokens", None)
    budget = getattr(req, "thinking_budget", None)
    if ceiling is None and budget is None:
        return None
    from oida.recipes import PassLimits

    return PassLimits(max_new_tokens=ceiling, thinking_budget=budget)


def dispatch_deadline(passes, *, now=None, wall=None) -> float:
    """The monotonic time after which no further pass of a listening is dispatched.

    A caller's deadline, when one was sent, is the bound. Otherwise each requested pass
    gets 120 s. A single 120 s bound for the whole listening (13 September) refused the
    second pass of a two-pass route whenever the first ran long on this M1 Max: a Phase 3
    loop's field listening was refused at 190 s under an 1800 s window (24 September).
    """
    from oida.operation_control import current_deadline

    now = time.monotonic() if now is None else now
    caller = current_deadline()
    if caller is not None:
        return now + max(0.0, caller - (time.time() if wall is None else wall))
    return now + 120 * max(1, len(passes or []))


_CAPTURE_DIRECTIONS = {"past", "future", "live"}


def _capture_direction(value: str) -> str:
    direction = str(value or "").strip().lower()
    if direction not in _CAPTURE_DIRECTIONS:
        raise ValueError(
            f"capture_direction must be one of {sorted(_CAPTURE_DIRECTIONS)}, got {direction!r}"
        )
    return direction


def _capture_info(req: "ListenEventRequest") -> dict[str, object] | None:
    """Normalize the spec v1.2 capture block from a listen request."""
    if (
        req.capture_direction is None
        and req.capture_seconds is None
        and not req.capture_trigger
    ):
        return None
    info: dict[str, object] = {}
    if req.capture_direction is not None:
        info["direction"] = _capture_direction(req.capture_direction)
    if req.capture_seconds is not None:
        seconds = float(req.capture_seconds)
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("capture_seconds must be a finite number >= 0")
        info["seconds"] = seconds
    if req.capture_trigger:
        info["trigger"] = str(req.capture_trigger)
    info["triggered_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return info


def _validated_location(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """Light spec v1.2 location validation; extra keys pass through."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("location must be an object with lat/lon")
    lat, lon = value.get("lat"), value.get("lon")
    if (
        not isinstance(lat, (int, float))
        or not math.isfinite(float(lat))
        or not -90.0 <= float(lat) <= 90.0
    ):
        raise ValueError("location.lat must be a number in [-90, 90]")
    if (
        not isinstance(lon, (int, float))
        or not math.isfinite(float(lon))
        or not -180.0 <= float(lon) <= 180.0
    ):
        raise ValueError("location.lon must be a number in [-180, 180]")
    normalized = {**value, "lat": float(lat), "lon": float(lon)}
    for key in ("accuracy_m", "altitude_m"):
        if key not in value or value[key] is None:
            continue
        item = value[key]
        if not isinstance(item, (int, float)) or not math.isfinite(float(item)):
            raise ValueError(f"location.{key} must be a finite number")
        if key == "accuracy_m" and float(item) < 0:
            raise ValueError("location.accuracy_m must be >= 0")
        normalized[key] = float(item)
    return normalized


def save_upload(file: UploadFile) -> dict[str, object]:
    from oida.operation_control import checkpoint, OperationCancelled

    checkpoint()
    upload_root = uploads_dir()
    upload_root.mkdir(parents=True, exist_ok=True)
    original = sanitize_filename(file.filename or "recording.webm")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    raw_path = upload_root / f"{stamp}-{secrets.token_hex(4)}-{original}"
    try:
        total = 0
        with raw_path.open("wb") as handle:
            while True:
                checkpoint()
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise _UploadTooLargeError()
                handle.write(chunk)
    except _UploadTooLargeError:
        cleanup_failed_upload(raw_path)
        raise HTTPException(
            status_code=413,
            detail=f"upload exceeds the maximum size of {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB",
        ) from None
    except (OSError, OperationCancelled):
        cleanup_failed_upload(raw_path)
        raise

    try:
        checkpoint()
        _norm = getattr(sys.modules.get("oida.server"), "normalize_audio", normalize_audio)
        normalized_path, normalization_error = _norm(raw_path)
        checkpoint(seal=True)
    except OperationCancelled:
        cleanup_failed_upload(raw_path)
        raise
    if normalization_error:
        cleanup_failed_upload(raw_path)
        raise HTTPException(status_code=422, detail=normalization_error)
    return {
        "filename": original,
        "content_type": file.content_type,
        "path": str(normalized_path),
        "raw_path": str(raw_path),
        "normalized": normalized_path != raw_path,
        "processing": upload_processing_info(raw_path, normalized_path),
        "sha256": sha256_file(normalized_path),
    }


def sample_tone_path(root: Path) -> Path:
    path = root / "samples" / "oida-tone.wav"
    if path.exists():
        return path
    import numpy as np
    import soundfile as sf

    path.parent.mkdir(parents=True, exist_ok=True)
    sample_rate = 16_000
    t = np.arange(sample_rate, dtype=np.float32) / sample_rate
    samples = (0.15 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    sf.write(path, samples, sample_rate)
    return path


def normalize_audio(path: Path) -> tuple[Path, str | None]:
    if path.suffix.lower() in {".wav", ".wave"}:
        return path, None
    target = path.with_suffix(".wav")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return (
            path,
            "ffmpeg is required to convert uploaded or recorded non-WAV audio to WAV.",
        )
    try:
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-i",
                str(path),
                "-vn",
                "-acodec",
                "pcm_s16le",
                "-ar",
                "48000",
                "-ac",
                "2",
                str(target),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return (
            path,
            "ffmpeg timed out converting the uploaded audio; the file may be malformed.",
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip().splitlines()
        suffix = f" ffmpeg: {detail[-1]}" if detail else ""
        return path, f"Could not convert uploaded audio to WAV.{suffix}"
    if not target.exists():
        return path, "ffmpeg completed but did not produce a WAV file."
    return target, None


def upload_processing_info(raw_path: Path, normalized_path: Path) -> dict[str, object]:
    decoded_to_wav = normalized_path != raw_path
    return {
        "decoded_to_wav": decoded_to_wav,
        "selected_input": str(normalized_path),
        "raw_input": str(raw_path),
        "codec_policy": "Uploaded non-WAV audio is decoded with FFmpeg to PCM WAV for reliable local processing.",
        "moss_input": "MOSS-Audio loads the selected path and internally converts it to 16 kHz mono.",
        "dsp_input": "oida keeps the selected local audio path for DSP measurements before claim mapping.",
    }


def cleanup_failed_upload(raw_path: Path) -> None:
    candidates = {raw_path, raw_path.with_suffix(".wav")}
    for candidate in candidates:
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass


def sanitize_filename(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(name).name).strip("-")
    return stem or "audio-upload"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _require_existing_path(path: str | Path) -> Path:
    resolved = Path(path).expanduser().resolve()
    if not resolved.exists():
        raise ValueError(f"audio path does not exist: {resolved}")
    if not resolved.is_file():
        raise ValueError(f"audio path is not a file: {resolved}")
    return resolved


def _rerun_path(event: dict[str, object], path_override: str | None = None) -> Path:
    segment = event.get("segment") if isinstance(event.get("segment"), dict) else {}
    data_ref = (
        segment.get("data_ref") if isinstance(segment.get("data_ref"), dict) else {}
    )
    path_value = path_override or data_ref.get("uri")
    if not path_value:
        raise ValueError(
            "route rerun requires an event segment with data_ref.uri or an explicit path"
        )
    path = Path(str(path_value)).expanduser().resolve()
    if not path.exists():
        raise ValueError(f"route rerun audio path does not exist: {path}")
    if not path.is_file():
        raise ValueError(f"route rerun audio path is not a file: {path}")
    return path


def _rerun_segment(
    event: dict[str, object],
    *,
    path_override: str | None = None,
    privacy_mode: str | None = None,
    raw_audio_policy: str | None = None,
) -> tuple[Path, AudioSegment, PrivacyMode, RawAudioPolicy]:
    path = _rerun_path(event, path_override)
    segment = event.get("segment") if isinstance(event.get("segment"), dict) else {}
    resolved_privacy = _privacy_mode(
        str(
            privacy_mode
            or event.get("privacy_mode")
            or segment.get("privacy_mode")
            or "session"
        )
    )
    resolved_policy = _raw_audio_policy(
        str(
            raw_audio_policy
            or event.get("raw_audio_policy")
            or _segment_raw_audio_policy(segment)
            or "external_ref"
        )
    )
    metadata = (
        dict(segment.get("metadata"))
        if isinstance(segment.get("metadata"), dict)
        else {}
    )
    metadata["route_rerun"] = {
        "from_event_id": event.get("id"),
        "previous_route_ids": _event_route_ids(event),
        "user_initiated": True,
    }
    segment_obj = audio_segment_from_path(
        path,
        source=_source_descriptor_from_event(event, path),
        privacy_mode=resolved_privacy,
        ephemeral=bool(segment.get("ephemeral", resolved_policy != "external_ref")),
        metadata=metadata,
    )
    return path, segment_obj, resolved_privacy, resolved_policy


def _source_descriptor_from_event(
    event: dict[str, object], path: Path
) -> AudioSourceDescriptor:
    source = event.get("source") if isinstance(event.get("source"), dict) else {}
    source_type = str(source.get("type") or "file")
    if source_type not in {
        "live_input",
        "system_output",
        "file",
        "buffer",
        "generated",
        "external_stream",
    }:
        source_type = "file"
    details = source.get("details") if isinstance(source.get("details"), dict) else {}
    return source_for_path(
        path,
        source_type=source_type,  # type: ignore[arg-type]
        label=str(source.get("label")) if source.get("label") else None,
        device_id=str(source.get("device_id")) if source.get("device_id") else None,
        platform=str(source.get("platform")) if source.get("platform") else None,
        details=details,
    )


def _segment_raw_audio_policy(segment: dict[str, object]) -> str | None:
    metadata = (
        segment.get("metadata") if isinstance(segment.get("metadata"), dict) else {}
    )
    value = metadata.get("raw_audio_policy")
    return str(value) if value else None


def _event_route_ids(event: dict[str, object]) -> list[str]:
    routes = event.get("routes") if isinstance(event.get("routes"), list) else []
    return [
        str(route.get("route_id"))
        for route in routes
        if isinstance(route, dict) and route.get("route_id")
    ]


def _stable_json_hash(value: dict[str, Any]) -> str:
    payload = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _privacy_mode(value: str) -> PrivacyMode:
    if value in {"ephemeral", "session", "saved", "incognito"}:
        return value  # type: ignore[return-value]
    raise ValueError(f"unknown privacy mode: {value}")


def _raw_audio_policy(value: str) -> RawAudioPolicy:
    if value in {"not_stored", "temp", "saved", "external_ref"}:
        return value  # type: ignore[return-value]
    raise ValueError(f"unknown raw audio policy: {value}")


def _audio_source_type(value: str) -> SourceType:
    if value in {
        "live_input",
        "system_output",
        "file",
        "buffer",
        "generated",
        "external_stream",
    }:
        return value  # type: ignore[return-value]
    raise ValueError(f"unknown audio source type: {value}")
