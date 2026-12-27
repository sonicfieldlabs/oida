"""One-shot agent listening. Discovery and qualification are operator CLI actions."""

from __future__ import annotations

import asyncio
import base64
import threading
from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from oida.agent_listening import AgentListening, ListeningRequest, Target
from oida.agent_listening.contracts import MAX_WAV, REVISION, Packet, Refusal, digest
from oida.operation_control import OperationCancelled, checkpoint
from oida.routes.perception_policy import check_window
from oida.speech_privacy import SpeechRefusal, screen


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation_id: str = Field(pattern="^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")
    target: Target
    wav_base64: str = Field(min_length=1, max_length=MAX_WAV * 4 // 3)
    consent_granted: bool
    allow_external_audio: bool
    allow_speech: bool
    allow_external_text: bool = False
    include_identity: bool = False
    focus_question: str | None = Field(default=None, max_length=1800)


def status(ctx):
    value = ctx.agent_listener.status()
    value["allow_external_audio"] = bool(
        ctx.reasoning_settings.load().allow_external_audio
        and not ctx.background.config.incognito
    )
    return value


def approved(ctx):
    info = status(ctx)
    return {
        "agent-" + row["deployment_id"] + "-" + row["effort"]: Target.model_validate(
            {k: row[k] for k in Target.model_fields}
        )
        for row in info["models"]
        if row.get("qualified") and info["allow_external_audio"]
    }


def check_source(ctx, source, seconds):
    if (
        ctx.background.config.incognito
        or not ctx.reasoning_settings.load().allow_external_audio
    ):
        raise HTTPException(423, "External listening is disabled")
    checker = ctx.covenant_store.engine()
    if checker:
        check_window(checker, seconds)
        # A free-form external report cannot guarantee selective redaction.
        if (
            checker.refuse_source(source)
            or checker.refuse_quiet_hours()
            or any(
                checker.covenant.rules_for(verb)
                for verb in ("ignore", "do_not_reveal", "do_not_retain")
            )
        ):
            raise HTTPException(
                423, "External listening withheld by the active covenant"
            )
    return checker


def listen(
    ctx,
    *,
    target: Target,
    operation: str,
    wav: bytes,
    source: str,
    bus: str,
    consent: bool,
    audio: bool,
    speech: bool,
    text: bool,
    include_identity: bool,
    focus: str | None,
    cancelled: Callable[[], bool],
):
    if (
        not consent
        or not audio
        or not speech
        or ((focus or include_identity) and not text)
    ):
        raise HTTPException(423, "Explicit grants required for this submission")
    if target not in approved(ctx).values():
        raise HTTPException(423, "This exact target is not enabled and qualified")
    try:
        fingerprint = digest(wav)
        packet = Packet.prepare(wav, fingerprint)
        seconds = packet.evidence["frames"] / packet.evidence["sample_rate"]
        checker = check_source(ctx, source, seconds)
        if checker and checker.speech_privacy_rule():
            screen(packet.wav)
    except (Refusal, SpeechRefusal) as exc:
        raise HTTPException(423, "WAV or speech screening refused this input") from exc
    identity = ctx.listening_identity_store.snapshot() if include_identity else None
    request = ListeningRequest(
        **target.model_dump(),
        operation=operation,
        source_id=source,
        bus_id=bus,
        source_sha256=fingerprint,
        identity=(identity.text or None) if identity else None,
        focus_question=(focus or "").strip() or None,
        allow_external_audio=audio,
        allow_speech=speech,
        allow_external_text=text,
    )

    def interrupted():
        try:
            checkpoint()
        except OperationCancelled:
            return True
        return cancelled()

    def authorize(candidate):
        current = check_source(ctx, source, seconds)
        return (
            candidate == request
            and not interrupted()
            and (current and current.covenant) == (checker and checker.covenant)
            and (
                identity is None or identity == ctx.listening_identity_store.snapshot()
            )
        )

    result = ctx.agent_listener.listen(
        request, wav, authorize=authorize, cancelled=interrupted
    )
    if result["status"] == "completed":
        if not authorize(request):
            raise HTTPException(423, "Permission changed before disclosure")
        receipt = result.get("receipt") or {}
        expected = {
            "contract": REVISION,
            "operation": operation,
            "requested": target.model_dump(),
            "effective_model": target.model_id,
            "effort": target.effort,
            "status": "completed",
            "delivery": "accepted",
        }
        if (
            receipt.get("submitted") is not True
            or receipt.get("rerouted")
            or receipt.get("error")
            or result.get("error")
            or any(receipt.get(k) != v for k, v in expected.items())
        ):
            raise HTTPException(
                502, "Unconfirmed agent receipt. Check the operation before retrying."
            )
    else:
        result["report"] = None
    result["outcome"] = result["status"]
    result["retention_allowed"] = False
    return result


def build_router(ctx):
    ctx.agent_listener = AgentListening(
        (ctx.config.data_dir / "agent-listening").resolve()
    )
    router = APIRouter(prefix="/agent-listening")

    @router.get("/status")
    def agent_status(request: Request):
        ctx.require_local_admin(request)
        return status(ctx)

    @router.post("/listen")
    async def submit(body: Turn, request: Request):
        ctx.require_local_admin(request)
        stopped = threading.Event()

        def execute():
            try:
                wav = base64.b64decode(body.wav_base64, validate=True)
            except ValueError as exc:
                raise HTTPException(400, "Expected a base64 WAV") from exc
            return listen(
                ctx,
                target=body.target,
                operation=body.operation_id,
                wav=wav,
                source="file",
                bus="main",
                consent=body.consent_granted,
                audio=body.allow_external_audio,
                speech=body.allow_speech,
                text=body.allow_external_text,
                include_identity=body.include_identity,
                focus=body.focus_question,
                cancelled=stopped.is_set,
            )

        work = asyncio.create_task(
            asyncio.to_thread(ctx.operations.run, body.operation_id, execute)
        )
        try:
            while not work.done():
                await asyncio.wait({work}, timeout=0.25)
                if not work.done() and await request.is_disconnected():
                    stopped.set()
            return await work
        finally:
            stopped.set()

    return router
