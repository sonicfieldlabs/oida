"""Translate owner captures into the standard listening pipeline."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException

from oida.routes.models import CaptureControls, ListenEventRequest
from oida.routes.perception_policy import check_input, check_window, require_current


@dataclass
class OwnerCapture:
    """Trusted capture facts, never populated by the public listen-event schema."""

    trace_tag: str | None = None
    native_route: dict | None = None
    live_segment: dict | None = None
    trace: dict | None = None
    discard_capture: bool = False

    def source_options(self, req, metadata):
        if self.native_route is None:
            return {}
        route = self.native_route
        metadata.update(
            source_adapter="macos-screencapturekit-system-audio",
            capture_duration_s=req.capture_seconds,
            capture_direction=req.capture_direction,
            capture_trigger=req.capture_trigger,
            analysis_user_initiated=True,
            source_route=route,
            capture_scope=route.get("capture_scope"),
            model_input_policy=route.get("model_input_policy"),
            claim_limits=route.get("claim_limits"),
        )
        return {
            "platform": str(route.get("platform") or ""),
            "details": {
                "source_route": route,
                "capture_scope": route.get("capture_scope"),
                "capture_adapter": route.get("adapter"),
            },
        }

    def finish(self, ctx, event, checker):
        from oida.retention import may_retain

        private = (
            ctx.background.config.incognito or event["privacy_mode"] == "incognito"
        )
        self.discard_capture = bool(
            private or (checker and checker.forbids_retention("raw-audio"))
        )
        if not self.trace_tag:
            return
        if may_retain(
            event["privacy_mode"], checker, incognito=ctx.background.config.incognito
        ):
            self.trace = ctx.memory.remember(event, tags=[self.trace_tag])
            event.setdefault("memory", {})["saved_trace_id"] = self.trace["id"]
        elif checker and checker.forbids_retention("memory"):
            event["covenant"].setdefault("withheld", []).append(
                {"rule": "do_not_retain", "subject": "memory", "count": 1}
            )


def capture_controls(req):
    return req.model_dump(include=set(CaptureControls.model_fields), exclude_none=True)


def live_capture_guard(ctx, session_id, seconds, consent_granted, *, historical=False):
    session = ctx.live.ensure_active(session_id)
    checker = ctx.covenant_store.engine()
    check_input(checker, session.source_type, consent_granted, raw_storage=True)
    # capture_last has a 250 ms minimum and a physical ring capacity.
    duration = seconds if historical else max(0.25, min(seconds, session.ring_seconds))

    def before_write(measured_seconds):
        if ctx.background.config.incognito:
            raise HTTPException(423, "Private listening cannot retain live captures")
        require_current(
            ctx.covenant_store, checker, session.source_type, consent_granted
        )
        check_window(checker, measured_seconds)

    before_write(duration)
    return before_write


def analyze_capture(ctx, capture, req, preset_id, *, remember=False):
    segment = capture["segment"]
    source = segment["source"]
    private = ctx.background.config.incognito
    request = ListenEventRequest(
        path=capture["path"],
        route_preset=preset_id,
        privacy_mode="incognito" if private else "ephemeral",
        source_type=source["type"],
        source_label=source.get("label"),
        device_id=source.get("device_id"),
        raw_audio_policy="temp",
        enabled_skill_ids=req.enabled_skill_ids,
        disabled_skill_ids=req.disabled_skill_ids,
        song_id=req.song_id and not private,
        expected_source_sha256=segment["data_ref"]["sha256"],
        **capture_controls(req),
    )
    owner = OwnerCapture(
        live_segment={**segment, "privacy_mode": request.privacy_mode},
        trace_tag="background-capture" if remember else None,
    )
    result = ctx.execute_listen_event(request, owner_capture=owner)
    return {**capture, **result, "trace": owner.trace}
