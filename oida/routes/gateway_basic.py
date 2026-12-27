"""Gateway manifest/schema/route endpoints, upload, operations, and simple audio endpoints."""

from __future__ import annotations

import copy
import json
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, UploadFile

from harness.akouo.routing import routing_plan
from oida import __version__
from oida.akouo_skills import akouo_manifest
from oida.config import REPO_ROOT
from oida.gateway import GATEWAY_CONTRACT, gateway_manifest
from oida.reporting import caption, direct_analysis, events, music, speech, transcribe
from oida.reportschema import dump_model
from oida.routes.helpers import (
    iter_routes,
    sample_tone_path,
)
from oida.routes.perception_policy import legacy_perception, save_admitted_upload
from oida.routes.models import (
    specialist_listen,
    CaptionRequest,
    GatewayRouteRequest,
    MossAnalysisRequest,
    PathRequest,
    TranscribeRequest,
)


def build_router(ctx) -> tuple[APIRouter, APIRouter]:
    gateway_router = APIRouter()
    basic_router = APIRouter()
    LOGGER = ctx.logger
    app = ctx.app
    config = ctx.config
    engine = ctx.engine
    engine_status = ctx.engine_status
    listening_identity_store = ctx.listening_identity_store
    memory = ctx.memory
    operations = ctx.operations
    owner_journal = ctx.owner_journal
    sonicfield = ctx.sonicfield

    router = gateway_router
    @router.get("/gateway")
    def gateway_manifest_endpoint() -> dict[str, object]:
        return gateway_manifest(version=__version__)

    @router.get("/gateway/capabilities")
    def gateway_capabilities_endpoint() -> dict[str, object]:
        manifest = gateway_manifest(version=__version__)
        optional_components = copy.deepcopy(manifest.get("optional_components") or {})
        germ = (
            optional_components.get("germ")
            if isinstance(optional_components.get("germ"), dict)
            else {}
        )
        germ["bridge_available"] = any(
            getattr(route, "path", None) == "/germ/handoff"
            for route in iter_routes(app.routes)
        )
        optional_components["germ"] = germ
        optional_components["public_research"] = {
            **sonicfield.public.status(),
            "reference_contract":"oida/research-reference/v1",
            "context_contract":"oida/research-context/v1",
            "reference_schema":"/sonicfield/schema/reference",
            "context_schema":"/sonicfield/schema/context",
        }
        try:
            identity_status = listening_identity_store.status()
            listening_identity: dict[str, object] = {
                key: value
                for key, value in identity_status.items()
                if key not in {"text", "path"}
            }
        except ValueError:
            LOGGER.exception("listening identity status failed")
            listening_identity = {
                "filename": "LISTENING.md",
                "active": False,
                "error": "listening identity unavailable",
            }
        return {
            "contract": GATEWAY_CONTRACT,
            "gateway": manifest,
            "engine": engine_status(),
            "akouo": akouo_manifest(),
            "listening_identity": listening_identity,
            "memory": {
                "available": True,
                "trace_count": len(memory.list(limit=None)),
                "accounts": manifest["memory_accounts"],
            },
            "optional_components": optional_components,
            "host_perception_schema": "/gateway/schema/host-perception",
        }

    @router.get("/gateway/schema/host-perception")
    def gateway_host_schema_endpoint() -> dict[str, object]:
        path = REPO_ROOT / "oida" / "schemas" / "host-perception.schema.json"
        return json.loads(path.read_text(encoding="utf-8"))

    @router.get("/gateway/schema/listening-event")
    def gateway_listening_event_schema_endpoint() -> dict[str, object]:
        path = REPO_ROOT / "oida" / "schemas" / "listening-event.schema.json"
        return json.loads(path.read_text(encoding="utf-8"))

    @router.get("/gateway/schema/listening-context")
    def gateway_listening_context_schema_endpoint() -> dict[str, object]:
        from akouo_contract import schema_path

        path = schema_path("listening-context")
        return json.loads(path.read_text(encoding="utf-8"))

    @router.get("/gateway/schema/route-outcome")
    def gateway_route_outcome_schema_endpoint() -> dict[str, object]:
        path = REPO_ROOT / "oida" / "schemas" / "route-outcome.schema.json"
        return json.loads(path.read_text(encoding="utf-8"))

    @router.post("/gateway/route")
    def gateway_route_endpoint(req: GatewayRouteRequest) -> dict[str, object]:
        try:
            return {
                "contract": GATEWAY_CONTRACT,
                "routing_plan": routing_plan(
                    req.object_listened_to,
                    command=req.command,
                    evidence_level=req.evidence_level,
                ),
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


    router = basic_router
    @router.post("/upload")
    def upload_endpoint(
        file: UploadFile = File(...), operation_id: str | None = Form(None),
        consent_granted: Literal["true", "false"] = Form("false"),
    ) -> dict[str, object]:
        return operations.run(
            operation_id, lambda: save_admitted_upload(ctx, file, "file", consent_granted == "true")
        )

    @router.get("/operations/{identifier}")
    def operation_receipt(identifier: str):
        receipt = owner_journal.get("operation", identifier)
        if receipt is None:
            raise HTTPException(404, "unknown operation")
        return receipt

    @router.post("/operations/{identifier}/cancel")
    def cancel_operation(identifier: str):
        return {
            "cancel_requested": operations.cancel(identifier),
            "scope": "before publication commit; model computation may finish but late output is discarded",
        }

    @router.get("/sample-tone")
    def sample_tone_endpoint() -> dict[str, object]:
        path = sample_tone_path(config.data_dir)
        return {
            "path": str(path),
            "sample": True,
            "raw_audio_policy": "generated_local_fixture",
        }

    @router.post("/transcribe")
    def transcribe_endpoint(req: TranscribeRequest) -> dict[str, object]:
        try:
            with legacy_perception(ctx, req, "transcribe") as (path, *_):
                gate = None
                if req.speech_quality_threshold is not None:
                    from oida.routes.analysis import SpeechQuality
                    gate = app.state.speech_quality_gate(SpeechQuality(
                        audio_path=path, threshold=req.speech_quality_threshold,
                        consent_granted=req.consent_granted))
                    if gate.get("outcome") in {"refused", "withheld"}:
                        return gate
                    if gate.get("recommendation") != "direct":
                        return {"outcome": "review", "speech_quality": gate}
                result, engine_result = transcribe(engine, path, req.timestamps)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"transcript": dump_model(result), "engine": dump_model(engine_result),
                **({"speech_quality": gate} if gate is not None else {})}

    @router.post("/bioacoustics")
    def bioacoustics_endpoint(req: PathRequest) -> dict[str, object]:
        return specialist_listen(ctx,req,"bioacoustics")

    @router.post("/events")
    def events_endpoint(req: PathRequest) -> dict[str, object]:
        if req.specialist:
            return specialist_listen(ctx, req, req.specialist, None)
        try:
            with legacy_perception(ctx, req, "events") as (path, *_):
                result, engine_result = events(engine, path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"events": dump_model(result), "engine": dump_model(engine_result)}

    @router.post("/caption")
    def caption_endpoint(req: CaptionRequest) -> dict[str, object]:
        if req.specialist:
            return specialist_listen(ctx, req, req.specialist, "Caption the audible scene.")
        try:
            with legacy_perception(ctx, req, "caption") as (path, *_):
                result, engine_result = caption(engine, path, req.detail)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"caption": dump_model(result), "engine": dump_model(engine_result)}

    @router.post("/speech")
    def speech_endpoint(req: PathRequest) -> dict[str, object]:
        try:
            with legacy_perception(ctx, req, "speech") as (path, *_):
                result, engine_result = speech(engine, path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"speech": dump_model(result), "engine": dump_model(engine_result)}

    @router.post("/music")
    def music_endpoint(req: PathRequest) -> dict[str, object]:
        if req.specialist:
            return specialist_listen(ctx, req, req.specialist, "Describe harmonic, rhythmic and mix evidence.")
        try:
            with legacy_perception(ctx, req, "music") as (path, *_):
                result, engine_result = music(engine, path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"music": dump_model(result), "engine": dump_model(engine_result)}

    @router.post("/moss-analysis")
    def moss_analysis_endpoint(req: MossAnalysisRequest) -> dict[str, object]:
        try:
            with legacy_perception(ctx, req, "moss_analysis") as (path, *_):
                result, engine_result = direct_analysis(
                    engine, path, req.mode, req.thinking_budget
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"analysis": result, "engine": dump_model(engine_result)}


    return gateway_router, basic_router
