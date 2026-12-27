"""Private DAW capture grants. No credentials or HTTP targets come from a project."""

from __future__ import annotations

import base64
import hashlib
import io
import math
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, NamedTuple

import numpy as np
import soundfile as sf
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from harness.akouo.routing import available_harness_controls
from oida.akouo_skills import akouo_manifest, route_preset
from oida.reasoning.audio_router import report_roles
from oida.reasoning.audio_selection import selector, use_audio_model
from oida.reasoning.model_catalog import MODEL_SPECS, find_model_spec
from oida.routes import agent_listening as agents
from oida.routes.models import GatewayListenRequest, WarmSelectionRequest
from oida.routes.perception_policy import check_window
from oida.speech_privacy import SpeechRefusal, screen

SOURCE = "daw_bus"
PRESETS = ("basic", "signal", "field", "voice", "music")
IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,80}")
MAX_BYTES = 48 * 1024**2
MAX_FRAME = 4 * MAX_BYTES // 3 + 16384


class Denied(Exception):
    """Only controlled, non-sensitive messages can leave the owner."""


def require(condition, message="Invalid DAW request"):
    if not condition:
        raise Denied(message)


class Prepare(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    sample_rate: int = Field(ge=8000, le=192000)
    seconds: int = Field(ge=1, le=30)
    buses: list[Literal["A", "B"]] = Field(min_length=1, max_length=2)
    channels: dict[str, int]
    consent_granted: bool
    allow_external_audio: bool = False
    allow_speech: bool = False
    allow_external_text: bool = False
    route_preset: str = "basic"
    audio_model: str = "instruct"
    listening_mode: str | None = None
    focus_question: str | None = Field(default=None, max_length=2048)
    group_id: str | None = Field(default=None, pattern="^[A-Za-z0-9_-]{8,64}$")
    group_size: int | None = Field(default=None, ge=2, le=8)
    group_slot: int | None = Field(default=None, ge=1, le=8)
    start_sample: int | None = None

    @property
    def frames(self):
        return self.sample_rate * self.seconds

    def validate_capture(self):
        require(self.consent_granted, "Click Listen to grant capture")
        require(self.buses in (["A"], ["B"], ["A", "B"]))
        require(
            set(self.channels) == set(self.buses)
            and all(x in (1, 2) for x in self.channels.values())
        )
        require(
            self.frames * sum(self.channels.values()) * 4 <= MAX_BYTES,
            "Shorten this capture",
        )
        require(self.route_preset in PRESETS, "Unsupported DAW preset")
        if self.group_id:
            require(
                len(self.buses) == 1
                and self.start_sample is not None
                and self.group_size
                and self.group_slot
                and self.group_slot <= self.group_size,
                "Invalid group or time range",
            )
        else:
            require(
                self.group_size is None
                and self.group_slot is None
                and self.start_sample is None
            )


class Observation(NamedTuple):
    label: str
    text: str
    rms: float
    evidence: str
    partial: bool = False


@dataclass
class Grant:
    instance: str
    operation: str
    plan: Prepare | None
    policy: str | None
    identity: str
    model: object
    expires: float
    token: str = field(default_factory=lambda: secrets.token_hex(24))
    cancelled: threading.Event = field(default_factory=threading.Event)
    submitted: bool = False
    active_op: str | None = None
    observations: list[Observation] = field(default_factory=list)
    epoch: int | None = None


def _decode(plan, audio, checker):
    require(
        isinstance(audio, dict) and set(audio) == set(plan.buses),
        "Missing or unexpected bus",
    )
    packets = {}
    for bus, channels in plan.channels.items():
        expected = plan.frames * channels * 4
        encoded = audio[bus]
        require(
            isinstance(encoded, str) and len(encoded) == 4 * ((expected + 2) // 3),
            "Frame count mismatch",
        )
        raw = base64.b64decode(encoded, validate=True)
        require(len(raw) == expected, "Frame count mismatch")
        data = np.frombuffer(raw, dtype="<f4").reshape(-1, channels)
        require(np.isfinite(data).all(), "Non-finite DAW sample")
        out = io.BytesIO()
        sf.write(out, data, plan.sample_rate, format="WAV", subtype="FLOAT")
        wav = out.getvalue()
        # Screen every bus before materializing or analysing even the first bus.
        if checker and checker.speech_privacy_rule():
            screen(wav)
        rms = math.sqrt(float(np.mean(np.square(data, dtype=np.float64))))
        packets[bus] = wav, rms, hashlib.sha256(raw).hexdigest()
    return packets


def _comparison(rows):
    readings = []
    evidence = []
    for label, text, rms, details, partial in rows:
        if not rms:
            text = "Digital silence. Upstream routing cannot be inferred."
        elif partial:
            text = "Partial result. " + text
        readings.append(f"{label} · {text}")
        level = f"{20 * math.log10(rms):.1f} dBFS RMS" if rms else "digital silence"
        evidence.append(f"{label} · {level} · {details}")
    if len(rows) > 1:
        low = min(rows, key=lambda row: row.rms)
        high = max(rows, key=lambda row: row.rms)
        if low.rms == high.rms:
            diff = "Equal measured RMS."
        elif low.rms == 0:
            diff = f"{low.label} is silent. {high.label} has the highest RMS."
        else:
            diff = f"{high.label} measures {20 * math.log10(high.rms / low.rms):.1f} dB above {low.label} in RMS."
        readings.append(
            f"Same window · {diff} Source identities and perceived loudness are unverified."
        )
    return "\n\n".join(readings), "\n".join(evidence)


class DawOwner:
    def __init__(self, ctx, *, clock=time.monotonic):
        self.ctx = ctx
        self.clock = clock
        self.condition = threading.Condition()
        self.jobs: dict[str, Grant] = {}
        self.sessions = {}
        self.seen = {}
        self.groups = {}
        self.closed = False
        self.compute = threading.BoundedSemaphore(2)

    def close(self):
        with self.condition:
            self.closed = True
            for job in self.jobs.values():
                self._cancel(job)
            self.jobs.clear()
            self.sessions.clear()
            self.seen.clear()
            self.condition.notify_all()

    def expire(self):
        """Release abandoned questions and grants even when the host goes away."""
        with self.condition:
            self._expire_locked(self.clock())

    def _expire_locked(self, now):
        self.jobs = {
            k: v for k, v in self.jobs.items() if v.submitted or v.expires > now
        }
        self.sessions = {k: v for k, v in self.sessions.items() if v[1] > now}
        self.seen = {k: v for k, v in self.seen.items() if v > now}

    def _models(self):
        if self.ctx.config.profile != "mac-mps":
            return {}
        return {
            spec.id: spec
            for spec in MODEL_SPECS
            if spec.provider_id == "oida_moss"
            and spec.selectable
            and (target := self.ctx.resolve_moss_model(spec.id))
            and (Path(target) / "config.json").is_file()
        }

    def _catalog(self, session):
        identity = self.ctx.listening_identity_store.snapshot()
        models = self._models()
        engine = self.ctx.engine.local_engine
        primary = getattr(engine, "primary", engine)
        rows = []
        for key, spec in models.items():
            ready = primary.peek_resident(self.ctx.resolve_moss_model(key))
            rows.append(
                dict(
                    id=key,
                    name=spec.name,
                    role=", ".join(spec.roles),
                    ready=ready is True,
                    local=True,
                    remote=False,
                    available=True,
                    qualified=True,
                    state="busy"
                    if ready is None
                    else "resident"
                    if ready
                    else "installed",
                )
            )
        for identifier, target in agents.approved(self.ctx).items():
            rows.append(
                dict(
                    id=identifier,
                    name=f"{target.harness} · {target.model_id} · {target.effort}",
                    provider=target.harness,
                    state="external",
                    qualified=True,
                    available=True,
                    remote=True,
                    local=False,
                )
            )
        return dict(
            session=session,
            model_id="instruct" if "instruct" in models else "",
            identity_active=identity.active,
            identity_sha256=identity.sha256,
            identity_url=f"http://127.0.0.1:{self.ctx.config.port}/#settings-listening",
            models=rows,
            modes=available_harness_controls()["selectable_modes"],
            presets=[
                dict(id=p["id"], name=p["name"])
                for p in akouo_manifest()["route_presets"]
                if p["id"] in PRESETS
            ],
        )

    def _authorize(self, plan):
        checker = self.ctx.covenant_store.engine()
        if checker:
            require(
                not (
                    checker.refuse_source(SOURCE)
                    or checker.refuse_quiet_hours()
                    or checker.refuse_missing_consent(
                        consent_granted=plan.consent_granted
                    )
                ),
                "DAW capture withheld by current covenant",
            )
            check_window(checker, plan.seconds)
        return checker, checker.covenant.sha256 if checker else None

    def _recheck(self, job):
        require(not job.cancelled.is_set() and not self.closed, "Listening cancelled")
        checker, revision = self._authorize(job.plan)
        require(revision == job.policy, "Listening policy changed")
        require(
            self.ctx.listening_identity_store.snapshot().sha256 == job.identity,
            "LISTENING.md changed · listen again",
        )
        return checker

    def _prepare(self, instance, operation, payload):
        plan = Prepare.model_validate(payload)
        plan.validate_capture()
        checker, revision = self._authorize(plan)
        preset = route_preset(plan.route_preset)
        passes = preset.moss_passes
        if checker:
            passes, _ = checker.filter_passes(passes)
        remote = plan.audio_model.startswith("agent-")
        spec = self._models().get(plan.audio_model) if passes and not remote else None
        if remote:
            require(
                plan.allow_external_audio
                and plan.allow_speech
                and (not plan.focus_question or plan.allow_external_text),
                "Grant external listening explicitly",
            )
            require(
                plan.route_preset == "basic"
                and not plan.listening_mode
                and len(plan.buses) == 1
                and not plan.group_id
                and plan.sample_rate <= 48000
                and len(plan.focus_question or "") <= 1800,
                "Use General on one bus up to 48 kHz",
            )
            agents.check_source(self.ctx, SOURCE, plan.seconds)
            require(
                plan.audio_model in agents.approved(self.ctx),
                "Unqualified agent target",
            )
        elif passes:
            require(spec, "Select an installed local MOSS model or Signal")
            if spec.integration_status == "configured_alias":
                spec = find_model_spec(
                    "oida_moss", self.ctx.resolve_moss_model(spec.id)
                )
                require(spec and spec.selectable, "Unqualified local checkpoint")
            with use_audio_model(selector(spec)):
                roles = report_roles(self.ctx.engine, passes)
            require(
                set(roles.values()).issubset(spec.roles),
                "Model does not support this preset",
            )
        model = selector(spec) if spec else None
        self.ctx.validate_listening_selection(
            None, plan.listening_mode, model, preset.id
        )
        job = Grant(
            instance,
            operation,
            plan,
            revision,
            self.ctx.listening_identity_store.snapshot().sha256,
            model,
            self.clock() + 120,
        )
        with self.condition:
            require(
                not self.closed
                and len(self.jobs) < 16
                and not any(j.instance == instance for j in self.jobs.values()),
                "Instance or owner busy",
            )
            if plan.group_id:
                require(
                    not any(
                        j.plan
                        and j.plan.group_id == plan.group_id
                        and j.plan.group_slot == plan.group_slot
                        for j in self.jobs.values()
                    ),
                    "Duplicate group slot",
                )
            self.jobs[operation] = job
        return dict(ticket=job.token, expires_in=120)

    def _cancel(self, job):
        job.cancelled.set()
        if job.active_op:
            try:
                self.ctx.operations.cancel(job.active_op)
            except HTTPException:
                pass
        self.condition.notify_all()

    def _external(self, job, packets):
        plan = job.plan
        bus, (raw, rms, original) = next(iter(packets.items()))
        target = agents.approved(self.ctx).get(plan.audio_model)
        require(target, "Agent target changed")
        samples, rate = sf.read(io.BytesIO(raw), dtype="float32", always_2d=True)
        require(
            np.max(np.abs(samples)) <= 1, "External PCM16 would clip · reduce level"
        )
        out = io.BytesIO()
        sf.write(out, samples, rate, format="WAV", subtype="PCM_16")
        self._recheck(job)
        result = agents.listen(
            self.ctx,
            target=target,
            operation=job.operation,
            wav=out.getvalue(),
            source=SOURCE,
            bus=bus,
            consent=plan.consent_granted,
            audio=plan.allow_external_audio,
            speech=plan.allow_speech,
            text=plan.allow_external_text,
            include_identity=plan.allow_external_text,
            focus=plan.focus_question,
            cancelled=job.cancelled.is_set,
        )
        require(
            result["status"] == "completed",
            "Agent did not complete · inspect the usage receipt",
        )
        report = result["report"]
        text = " ".join(row["claim"]["statement"] for row in report["features"])
        require(text, "No audible account returned")
        limits = " ".join(report.get("limitations") or [])
        evidence = (
            f"{target.harness} · {target.effort} · float32 {original[:16]} → PCM16 · "
            f"{report['input_refs'][0]} · {limits}"
        )
        return [Observation(bus, text[:3500], rms, evidence)], target.model_id

    def _analyze(self, job, packets):
        if job.plan.audio_model.startswith("agent-"):
            return self._external(job, packets)
        plan = job.plan
        rows = []
        model_id = "DSP only"
        for bus, (wav, rms, raw_hash) in packets.items():
            self._recheck(job)
            label = f"Track {plan.group_slot} · {bus}" if plan.group_id else bus
            source_hash = hashlib.sha256(wav).hexdigest()
            with TemporaryDirectory(dir=self.ctx.config.data_dir, prefix="daw-") as tmp:
                path = Path(tmp) / "bus.wav"
                path.write_bytes(wav)
                op = "daw_" + secrets.token_hex(16)
                request = GatewayListenRequest(
                    path=str(path),
                    source_type=SOURCE,
                    source_label=bus,
                    expected_source_sha256=source_hash,
                    operation_id=op,
                    consent_granted=True,
                    privacy_mode="incognito",
                    ephemeral_delivery=True,
                    raw_audio_policy="not_stored",
                    route_preset=plan.route_preset,
                    audio_model=job.model,
                    listening_mode=plan.listening_mode,
                    focus_question=plan.focus_question,
                    remember=False,
                    deadline_at=time.time() + 205,
                )
                request._daw_authorized = True
                job.active_op = op
                self._recheck(job)
                result = self.ctx.gateway_listen_endpoint(request)
                job.active_op = None
            self._recheck(job)
            event = result.get("listening_event") or {}
            require(
                result.get("outcome") == "listened"
                and event
                and not result.get("retention_allowed"),
                "Listening withheld",
            )
            identity = event.get("listening_identity") or {}
            require(
                identity.get("sha256") == job.identity,
                "Listening identity changed",
            )
            provenance = event.get("pass_provenance") or []
            if job.model:
                require(
                    provenance
                    and all(
                        row.get("actual_audio_model") == job.model.model_dump()
                        for row in provenance
                    ),
                    "Model receipt unavailable or mismatched",
                )
                model_id = job.model.model_id
            text = event.get("reading") or (event.get("aggregate") or {}).get(
                "short_summary"
            )
            require(text, "No listening account returned")
            receipt = event.get("listening_plan") or {}
            passes = receipt.get("pass_status") or {}
            partial = bool(job.model) and (
                not passes or any(value != "accepted" for value in passes.values())
            )
            statuses = ", ".join(f"{name} {value}" for name, value in passes.items())
            modes = ", ".join(
                f"{name} {value}"
                for name, value in (receipt.get("mode_status") or {}).items()
            )
            details = (
                f"{plan.frames} frames at {plan.sample_rate} Hz · {plan.channels[bus]} ch · "
                f"{plan.route_preset} · {model_id} · float32 {raw_hash[:16]} · WAV {source_hash[:16]} · "
                f"identity {job.identity[:12]} {identity.get('application', 'unknown')} · "
                f"{modes or 'no guided mode'}"
            )
            if job.model:
                details += f" · {statuses or 'pass status unknown'}"
            rows.append(Observation(label, text[:1500], rms, details, partial))
        return rows, model_id

    def _group(self, job, rows):
        plan = job.plan
        if not plan.group_id:
            return rows
        key = plan.group_id
        with self.condition:
            members = self.groups.setdefault(key, {})
            require(plan.group_slot not in members, "Group slot is in use")
            members[plan.group_slot] = job
            job.observations = rows
            self.condition.notify_all()
            deadline = time.monotonic() + 30
            try:
                while len(members) < plan.group_size:
                    self._recheck(job)
                    remaining = deadline - time.monotonic()
                    require(
                        remaining > 0 and self.groups.get(key) is members,
                        "Incomplete group · no comparison",
                    )
                    self.condition.wait(min(remaining, 0.5))
                combined = []
                for slot in range(1, plan.group_size + 1):
                    other = members.get(slot)
                    require(
                        other
                        and other.epoch == job.epoch
                        and all(
                            getattr(other.plan, name) == getattr(plan, name)
                            for name in (
                                "group_size",
                                "sample_rate",
                                "seconds",
                                "start_sample",
                                "route_preset",
                                "listening_mode",
                                "audio_model",
                            )
                        ),
                        "Incompatible group clock or listening plan",
                    )
                    self._recheck(other)
                    combined.extend(other.observations)
                return combined
            finally:
                if self.groups.get(key) is members:
                    del self.groups[key]
                    self.condition.notify_all()

    def _listen(self, job, body):
        checker = self._recheck(job)
        plan = job.plan
        job.epoch = body.get("epoch")
        start = body.get("start_sample")
        require(
            type(job.epoch) is int and (start is None or type(start) is int),
            "Unknown clock",
        )
        if plan.group_id:
            require(start == plan.start_sample, "Mismatched group offset")
        require(self.compute.acquire(timeout=10), "Listening engine busy")
        try:
            packets = _decode(plan, body.get("audio"), checker)
            rows, model = self._analyze(job, packets)
        finally:
            self.compute.release()
        observations = self._group(job, rows)
        reading, evidence = _comparison(observations)
        self._recheck(job)
        return dict(
            reading=reading,
            evidence=evidence,
            model_id=model,
            outcome="partial"
            if any(row.partial for row in observations)
            else "listened",
            start_sample=start,
            epoch=job.epoch,
            frames=plan.frames,
            retention_allowed=False,
        )

    def _dispatch(self, body):
        require(isinstance(body, dict) and body.get("v") == 1)
        instance, operation = body.get("instance_id"), body.get("operation_id")
        require(
            all(
                isinstance(x, str) and IDENTIFIER.fullmatch(x)
                for x in (instance, operation)
            )
        )
        op = body.get("op")
        now = self.clock()
        with self.condition:
            require(not self.closed, "DAW bridge closed")
            self._expire_locked(now)
            session = body.get("session")
            if op == "discover" and not session:
                require(
                    len(self.sessions) < 128 and instance not in self.sessions,
                    "Duplicate instance or session capacity reached",
                )
                session = secrets.token_hex(24)
            else:
                require(
                    instance in self.sessions and session == self.sessions[instance][0],
                    "Owner session changed · reconnect",
                )
            self.sessions[instance] = (session, now + 600)
            if op in ("prepare", "warm"):
                require(
                    operation not in self.seen and len(self.seen) < 4096,
                    "Operation already used or owner busy",
                )
                self.seen[operation] = now + 600
            elif op in ("listen", "cancel"):
                job = self.jobs.get(operation)
                require(
                    job and job.instance == instance, "Capture expired or unavailable"
                )
                if op == "cancel":
                    self._cancel(job)
                    if not job.submitted:
                        self.jobs.pop(operation)
                    return dict(outcome="cancelled")
                require(
                    not job.submitted and body.get("ticket") == job.token,
                    "Invalid or spent ticket",
                )
                job.submitted = True
        if op == "discover":
            # The capture worker renews its session while waiting for transport.
            # Revoke the outstanding grant if the source policy changed.
            with self.condition:
                job = self.jobs.get(operation)
                if job and job.instance == instance and not job.submitted:
                    try:
                        self._recheck(job)
                    except Exception:
                        self._cancel(job)
                        self.jobs.pop(operation, None)
                        raise
            return self._catalog(session)
        if op == "prepare":
            return self._prepare(
                instance,
                operation,
                {
                    k: v
                    for k, v in body.items()
                    if k not in ("op", "v", "instance_id", "session", "operation_id")
                },
            )
        if op == "warm":
            spec = self._models().get(body.get("audio_model", "instruct"))
            require(spec, "Select an installed local MOSS model")
            job = Grant(
                instance, operation, None, None, "", None, now + 240, submitted=True
            )
            job.active_op = "warm_" + secrets.token_hex(16)
            with self.condition:
                require(
                    not self.closed
                    and not any(j.instance == instance for j in self.jobs.values()),
                    "Instance busy",
                )
                self.jobs[operation] = job
        require(op in ("listen", "warm"))
        try:
            if op == "warm":
                result = self.ctx.warm_selection(
                    WarmSelectionRequest(
                        audio_model=selector(spec),
                        operation_id=job.active_op,
                        deadline_at=time.time() + 220,
                    )
                )
                require(not job.cancelled.is_set(), "Loading cancelled")
                require(
                    result.get("model_id") == spec.id
                    and result.get("deployment_id") == selector(spec).deployment_id
                    and result.get("status") == "ready",
                    "Model load could not be confirmed",
                )
                return dict(model_id=result["model_id"], outcome=result["status"])
            return self._listen(job, body)
        finally:
            with self.condition:
                self.jobs.pop(operation, None)

    def handle(self, body):
        try:
            result = dict(ok=True, **self._dispatch(body))
        except Denied as exc:
            result = dict(ok=False, error=str(exc))
        except SpeechRefusal:
            result = dict(ok=False, error="Withheld by speech screening")
        except HTTPException as exc:
            result = dict(
                ok=False,
                error={
                    400: "Unsupported listening settings",
                    409: "Operation interrupted",
                    423: "Withheld by listening policy",
                }.get(exc.status_code, "Owner unavailable"),
            )
        except (ValueError, TypeError, KeyError):
            result = dict(ok=False, error="Invalid DAW request")
        except Exception:
            result = dict(ok=False, error="Local listening unavailable")
        if isinstance(body, dict):
            for key in ("instance_id", "operation_id"):
                if isinstance(body.get(key), str) and IDENTIFIER.fullmatch(body[key]):
                    result[key] = body[key]
        return dict(v=1, **result)
