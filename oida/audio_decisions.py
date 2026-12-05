"""Audio decisions before a listening: an audio decision model chooses the AKOÚŌ route.

With ``route_preset: "auto"`` a listening first asks an audio decision model on this computer
(Qwen-Audio-3.1-Jev-Tiny, served by ``scripts/jev_worker.py`` at ``OIDA_AUDIO_DECISIONS_URL``) two
questions about the excerpt: whether a person speaks in it, and what it mostly is. The answers are
probabilities from a named model, kept on the listening event as ``audio_route``
(``oida/audio-route/v1``) and typed as inferred, never as heard or measured. From them the
listening takes one route:

- speech, when the owner allows speech routes for this listening: ``voice``; otherwise ``basic``;
- music: ``music``; an environmental or natural scene: ``field``;
- noise, static or a steady tone, said with confidence: ``signal`` (measured DSP facts, no model
  pass);
- anything said with less confidence: ``basic``.

When the model is not configured, not reachable or cannot decide, the listening takes ``basic``
and the record says why. Recursive deciders read the same block: AKOÚŌ's decider re-listens with
the ear the audio asked for, and a local planner sees it beside the records.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CONTRACT = "oida/audio-route/v1"
#: The route a listening takes when the audio cannot be decided.
FALLBACK = "basic"
#: Below this the decision model's answer does not choose a route.
CONFIDENT = 0.6
#: A speech probability at or above this counts as speech.
SPEECH = 0.8
#: Near-silent clips below these measured levels skip the audio decision model
#: (which hallucinates speech on near-silence) and route directly to signal.
SILENCE_RMS_DBFS = -55.0
SILENCE_PEAK_DBFS = -45.0

KINDS = {
    "music": "Music: instruments, singing, rhythm or melody",
    "environment": (
        "Environmental or natural sound: water, wind, rain, animals, birds, insects, a room's "
        "ambience, traffic or machines in a place"
    ),
    "speech": "Human speech",
    "noise": "Broadband electronic noise or radio static with no recognisable source",
    "tone": "A steady electronic tone or test signal",
}
QUESTIONS = [
    {
        "id": "speech",
        "task": "noul",
        "question": "Is there human speech in audio_0?",
        "criteria": {"true": "Speech is present", "false": "No speech"},
    },
    {"id": "kind", "task": "choice", "question": "What is the main content of audio_0?", "criteria": KINDS},
]
#: The route each kind of audio takes, and the AKOÚŌ ear it asks for.
ROUTES = {
    "music": ("music", "musical-aesthetic-listening"),
    "environment": ("field", "ecological-posthuman-listening"),
    "noise": ("signal", "signal-inspection-listening"),
    "tone": ("signal", "signal-inspection-listening"),
    "speech": ("voice", "voice-speech-listening"),
}


def configured_url() -> str | None:
    value = os.environ.get("OIDA_AUDIO_DECISIONS_URL", "").strip().rstrip("/")
    if not value:
        return None
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "localhost"}
        or port is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    return f"http://{parsed.hostname}:{port}"


_HEALTH: dict = {}
_HEALTH_LOCK = threading.Lock()
#: How long an answer about the model's health stands; the listening options are read often.
HEALTH_SECONDS = 30.0


def health(url: str | None = None, *, timeout: float = 1.0) -> dict:
    """Whether the decision model answers, for the listening options (read at most every 30 s)."""
    url = url or configured_url()
    if not url:
        return {"configured": False, "available": False}
    with _HEALTH_LOCK:
        cached = _HEALTH.get(url)
        if cached and time.monotonic() - cached[0] < HEALTH_SECONDS:
            return dict(cached[1])
    try:
        value = _request(url + "/health", None, timeout)
        found = {"configured": True, "available": bool(value.get("ready")), "model": value.get("model"), "device": value.get("device")}
    except (OSError, ValueError):
        found = {"configured": True, "available": False}
    with _HEALTH_LOCK:
        _HEALTH[url] = (time.monotonic(), found)
    return dict(found)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _request(url: str, body: dict | None, timeout: float) -> dict:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(request, timeout=timeout) as response:
        value = json.loads(response.read(256 * 1024))
    if not isinstance(value, dict):
        raise ValueError("the decision model answered with something other than an object")
    return value


def _signal_levels_dbfs(path) -> tuple[float, float] | None:
    """Cheaply measure (rms_dbfs, peak_dbfs) from a local audio file, or None if unreadable."""
    try:
        audio_path = Path(path)
        if not audio_path.is_file():
            return None
        import numpy as np
        import soundfile as sf

        with sf.SoundFile(str(audio_path)) as handle:
            if handle.frames <= 0:
                return (-120.0, -120.0)
            max_frames = int(min(handle.frames, max(1, handle.samplerate) * 60))
            samples = handle.read(max_frames, dtype="float32", always_2d=False)
        if samples.size == 0:
            return (-120.0, -120.0)
        peak = float(np.max(np.abs(samples)))
        rms = float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))
        rms_db = 20.0 * math.log10(rms) if rms > 1e-6 else -120.0
        peak_db = 20.0 * math.log10(peak) if peak > 1e-6 else -120.0
        return (rms_db, peak_db)
    except Exception:
        return None


def unload_model(url: str | None = None, *, timeout: float = 2.0) -> bool:
    """Ask the local Jev worker to release GPU weights when audio decisions are disabled."""
    url = url or configured_url()
    if not url:
        return False
    with _HEALTH_LOCK:
        _HEALTH.pop(url, None)
    try:
        _request(url + "/unload", {}, timeout)
        return True
    except (OSError, ValueError, urllib.error.URLError):
        return False


def choose(answers: dict, *, allow_speech: bool) -> dict:
    """The route a listening takes from the model's answers, with the reason, as a pure function."""
    speech = float(((answers.get("speech") or {}).get("noul")) or 0.0)
    kind_answer = answers.get("kind") or {}
    probabilities = {k: float(v) for k, v in (kind_answer.get("probabilities") or {}).items() if k in KINDS}
    kind = max(probabilities, key=probabilities.get) if probabilities else None
    confidence = probabilities.get(kind, 0.0) if kind else 0.0
    if speech >= SPEECH:
        if allow_speech:
            preset, ear, why = "voice", "voice-speech-listening", f"Speech is present ({speech:.2f})."
        else:
            preset, ear = FALLBACK, None
            why = f"Speech is present ({speech:.2f}); speech routes are not allowed for this listening, so it is heard generally."
        return dict(kind="speech", confidence=round(speech, 4), preset=preset, primary_ear=ear, reason=why)
    if kind and kind != "speech" and confidence >= CONFIDENT:
        preset, ear = ROUTES[kind]
        return dict(kind=kind, confidence=round(confidence, 4), preset=preset, primary_ear=ear,
                    reason=f"Mostly {kind} ({confidence:.2f}).")  # fmt: skip
    return dict(kind=kind, confidence=round(confidence, 4), preset=FALLBACK, primary_ear=None,
                reason="The audio decision is not confident enough to choose a specific route.")  # fmt: skip


def decide_route(path, *, allow_speech: bool = False, url: str | None = None, timeout: float = 30.0) -> dict:
    """Ask the decision model about an excerpt and choose its route. Never raises: a model that
    is not there or cannot decide leaves the listening on the general route, said in the block."""
    url = url or configured_url()
    started = time.perf_counter()
    block = {"contract": CONTRACT, "requested": "auto", "evidence_status": "inferred", "allow_speech": allow_speech}
    if not url:
        return {**block, "preset": FALLBACK, "status": "unconfigured",
                "reason": "No audio decision model is configured; the listening is heard generally."}  # fmt: skip
    levels = _signal_levels_dbfs(path)
    if levels is not None and levels[0] < SILENCE_RMS_DBFS and levels[1] < SILENCE_PEAK_DBFS:
        rms_db, peak_db = levels
        return {
            **block,
            "status": "decided",
            "evidence_status": "measured",
            "kind": "silence",
            "confidence": 1.0,
            "preset": "signal",
            "primary_ear": "signal-inspection-listening",
            "model": "oida-dsp-silence-gate",
            "signal_levels": {"rms_dbfs": round(rms_db, 1), "peak_dbfs": round(peak_db, 1)},
            "reason": (
                f"Near-silent audio (RMS {rms_db:.1f} dBFS, peak {peak_db:.1f} dBFS); "
                "routed to measured signal inspection without invoking the audio decision model."
            ),
            "ms": round(1000 * (time.perf_counter() - started)),
        }
    try:
        value = _request(url + "/decide", {"audio": str(path), "questions": QUESTIONS}, timeout)
        answers = value.get("answers")
        if not isinstance(answers, dict):
            raise ValueError("no answers")
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return {**block, "preset": FALLBACK, "status": "unavailable",
                "reason": f"The audio decision model did not decide ({type(exc).__name__}); the listening is heard generally.",
                "ms": round(1000 * (time.perf_counter() - started))}  # fmt: skip
    chosen = choose(answers, allow_speech=allow_speech)
    return {**block, **chosen, "status": "decided", "model": value.get("model"), "device": value.get("device"),
            "answers": answers, "ms": round(1000 * (time.perf_counter() - started))}  # fmt: skip


def context_view(block) -> dict | None:
    """What a recursive decider reads of a record's audio route: no paths, no audio."""
    if not isinstance(block, dict) or block.get("contract") != CONTRACT or block.get("status") != "decided":
        return None
    return {key: block.get(key) for key in ("kind", "confidence", "preset", "primary_ear", "model", "evidence_status")}


# -- settings --------------------------------------------------------------------------------

SETTINGS_CONTRACT = "oida/audio-decision-settings/v1"
#: The owner's switches, kept in Oída's data folder. Changing them needs no restart.
DEFAULT_SETTINGS = {
    # Off: an `auto` listening takes the general route and no excerpt is sent to the model.
    "enabled": True,
    # On: every listening, whatever its route, is asked about too and keeps the answer as evidence
    # for recursion; only `auto` routes let the answer choose the route.
    "evidence_for_every_listening": False,
    # Ask on one listening in this many (1: every one); the others say they were not asked.
    "every": 1,
}


class AudioDecisionSettings:
    def __init__(self, path):
        import threading
        from pathlib import Path

        self.path = Path(path)
        self.lock = threading.Lock()
        self.count = 0

    def read(self) -> dict:
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stored = {}
        value = {**DEFAULT_SETTINGS, **{k: v for k, v in stored.items() if k in DEFAULT_SETTINGS}}
        return {"contract": SETTINGS_CONTRACT, **value}

    def update(self, changes: dict) -> dict:
        if not isinstance(changes, dict) or set(changes) - set(DEFAULT_SETTINGS) - {"contract"}:
            raise ValueError("Settings hold enabled, evidence_for_every_listening and every")
        for key in ("enabled", "evidence_for_every_listening"):
            if key in changes and not isinstance(changes[key], bool):
                raise ValueError(f"{key} is true or false")
        if "every" in changes and (
            isinstance(changes["every"], bool) or not isinstance(changes["every"], int) or not 1 <= changes["every"] <= 100
        ):
            raise ValueError("every is a whole number from 1 to 100")
        with self.lock:
            value = {**self.read(), **{k: v for k, v in changes.items() if k in DEFAULT_SETTINGS}}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            temporary.replace(self.path)
        return value

    def asked(self, every: int) -> bool:
        """Whether this listening is one of the one-in-`every` that are asked."""
        with self.lock:
            self.count += 1
            return (self.count - 1) % max(1, every) == 0


def for_listening(requested: str, path, settings: AudioDecisionSettings, **kwargs) -> dict | None:
    """The audio decision a listening gets under the owner's settings, or None when it gets none.

    An `auto` route is always answered: decided, or the general route with the reason it was not
    asked (turned off, or not one of the listenings asked). Another route is asked only when
    evidence for every listening is on, and its route never changes (`applied: false`)."""
    current = settings.read()
    auto = requested in {"auto", "auto-speech"}
    if not auto and not current["evidence_for_every_listening"]:
        return None
    base = {"contract": CONTRACT, "requested": requested, "evidence_status": "inferred", "applied": auto}
    if not current["enabled"]:
        if not auto:
            return None
        return {**base, "status": "off", "preset": FALLBACK,
                "reason": "Audio decisions are turned off; the listening is heard generally."}  # fmt: skip
    if not settings.asked(current["every"]):
        if not auto:
            return None
        return {**base, "status": "not_asked", "preset": FALLBACK,
                "reason": f"Audio decisions ask one listening in {current['every']}; this one is heard generally."}  # fmt: skip
    block = decide_route(path, allow_speech=requested == "auto-speech" or kwargs.get("allow_speech", False))
    return {**block, "requested": requested, "applied": auto}
