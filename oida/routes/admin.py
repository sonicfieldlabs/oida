"""Health, engine, static UI, SonicField, listening identity, and covenant routes."""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse

from oida.akouo_skills import akouo_manifest
from oida.covenant import parse_covenant
from oida.listening_identity import ListeningIdentityConflict
from oida.raw_audio import upload_audio_status
from oida.routes.helpers import iter_routes
from oida.routes.models import (
    CovenantActivateRequest,
    CovenantSaveRequest,
    EngineModelBody,
    ListeningIdentitySaveRequest,
    WarmSelectionRequest,
    SonicFieldExploreRequest,
    SonicFieldRevealRequest,
)
from oida.sonicfield import terms_from_event
from oida.sources import source_registry_dict
from oida.system_audio import system_audio_status_dict


def build_router(ctx) -> tuple[APIRouter, dict[str, Any]]:
    router = APIRouter()
    LOGGER = ctx.logger
    app = ctx.app
    available_models = ctx.available_models
    background = ctx.background
    broadcaster = ctx.broadcaster
    config = ctx.config
    covenant_store = ctx.covenant_store
    engine = ctx.engine
    engine_status = ctx.engine_status
    event_stream_response = ctx.event_stream_response
    listening_identity_store = ctx.listening_identity_store
    operations = ctx.operations
    reasoning_budget = ctx.reasoning_budget
    sonicfield = ctx.sonicfield
    start_prewarm = ctx.start_prewarm
    static_dir = ctx.static_dir

    @router.get("/health")
    def health() -> dict[str, object]:
        from akousma.resource_admission import admission_status
        return {
            "admission": admission_status(),
            "ok": True,
            "name": "oida",
            "pid": os.getpid(),
            "legacy_name": "hmm, aear",
            "profile": config.profile,
            "host": config.host,
            "port": config.port,
            "data_dir": str(config.data_dir),
            "audio_dir": str(config.audio_dir),
            "trial_id": reasoning_budget.trial_id,
            "auth_required": bool(config.auth_token),
            "allow_hf_hub": config.allow_hf_hub,
            "hf_hub_offline": config.hf_hub_offline,
            "engine": engine_status(),
            "sonicfield": {
                "available": sonicfield.available,
                "root": str(sonicfield.root) if sonicfield.root else None,
            },
            "music_id": {
                "provider": "shazamio",
                "available": importlib.util.find_spec("shazamio") is not None,
                "default_enabled": False,
            },
        }

    @router.get("/engine/status")
    def engine_status_endpoint() -> dict[str, object]:
        return engine_status()

    @router.post("/engine/warm")
    def engine_warm_endpoint() -> dict[str, object]:
        started = start_prewarm()
        return {"started": started, **engine_status()}

    @router.post("/engine/warm-selection")
    def warm_selection(req: WarmSelectionRequest) -> dict[str, object]:
        from oida.engine_base import use_listening_model
        from oida.operation_control import checkpoint
        from oida.reasoning.audio_selection import resolve, use_audio_model

        def load():
            try:
                spec = resolve(req.audio_model)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            if spec.provider_id != "oida_moss" or config.profile != "mac-mps":
                raise HTTPException(400, "Only a local MOSS checkpoint can be loaded here")
            target = ctx.resolve_moss_model(spec.id)
            if not target or not (Path(target) / "config.json").is_file():
                raise HTTPException(400, "Selected checkpoint is not installed")
            local = engine.local_engine
            primary = getattr(local, "primary", local)
            kind = "instruct" if "fast_perception" in spec.roles else "thinking"
            with use_listening_model(target), use_audio_model(req.audio_model):
                checkpoint()
                if primary.model_id_for_kind(kind) != target:
                    raise HTTPException(409, "Selected checkpoint changed before loading")
                local.prewarm(kind)
                checkpoint()
                if not primary.is_resident(target):
                    raise HTTPException(409, "Selected checkpoint is no longer resident")
                return dict(status="ready", model_id=spec.id, deployment_id=req.audio_model.deployment_id,
                            checkpoint=Path(target).name, operation_id=req.operation_id)

        return operations.run(req.operation_id, load, deadline_at=req.deadline_at)

    @router.post("/engine/model")
    def engine_model_endpoint(req: EngineModelBody) -> dict[str, object]:
        kind = req.model_kind.strip().lower()
        if kind not in {
            "instruct",
            "thinking",
            "transcription",
            "music",
            "targeted_relisten",
        }:
            raise HTTPException(
                status_code=400,
                detail="model_kind must be instruct, thinking, transcription, music, or targeted_relisten",
            )
        matches = [item for item in available_models if req.model in {item["name"], item["path"], item["selector"]}]
        if len(matches) > 1:
            raise HTTPException(400, "Ambiguous checkpoint name; choose its exact local selector or configured path")
        selected = matches[0] if matches else None
        if selected is None:
            valid = (
                ", ".join(str(item["name"]) for item in available_models)
                or "none found in weights/ or explicitly configured paths"
            )
            raise HTTPException(
                status_code=400,
                detail=f"unknown MOSS model: {req.model}. Available: {valid}",
            )
        try:
            engine.set_model(kind, str(selected["path"]))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        started = start_prewarm(kind)
        status = engine_status()
        broadcaster.publish("engine", status)
        return {"assigned": {kind: selected["name"]}, "warming": started, **status}

    @router.get("/events/stream", responses=event_stream_response)
    async def events_stream_endpoint() -> Any:
        return StreamingResponse(
            broadcaster.stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.get("/sonicfield/status")
    def sonicfield_status_endpoint() -> dict[str, object]:
        return sonicfield.status()

    from oida.sonicfield_discovery import public_router

    router.include_router(public_router(sonicfield.public, operations))

    @router.post("/sonicfield/explore")
    def sonicfield_explore_endpoint(req: SonicFieldExploreRequest) -> dict[str, object]:
        try:
            terms = terms_from_event(req.event, extra_query=req.query)
            if not terms:
                raise ValueError(
                    "provide a listening event or a query to explore the Sonic Field"
                )
            limit = max(1, min(int(req.limit_per_surface), 12))
            result = sonicfield.explore(terms, limit_per_surface=limit)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {**result, "status": sonicfield.status()}

    @router.post("/sonicfield/reveal")
    def sonicfield_reveal_endpoint(req: SonicFieldRevealRequest) -> dict[str, object]:
        if not sonicfield.available or sonicfield.root is None:
            raise HTTPException(
                status_code=400, detail="Sonic Field root is not available"
            )
        target = Path(req.path).expanduser().resolve()
        # startswith(str) would accept sibling dirs like ".../sonicfield-evil"
        if not target.is_relative_to(sonicfield.root):
            raise HTTPException(
                status_code=400, detail="path is outside the Sonic Field root"
            )
        if not target.exists():
            raise HTTPException(status_code=404, detail="path does not exist")
        try:
            open_executable = Path("/usr/bin/open")
            if not open_executable.is_file():
                raise HTTPException(
                    status_code=501,
                    detail="revealing files is unavailable on this platform",
                )
            subprocess.run(
                [str(open_executable), "-R", str(target)], check=False, timeout=5
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            LOGGER.warning("Sonic Field reveal failed: %s", exc)
            raise HTTPException(
                status_code=500, detail="could not reveal the selected path"
            ) from exc
        return {"revealed": str(target)}

    @router.get("/", response_class=HTMLResponse)
    def root() -> FileResponse:
        # no-cache: without it browsers reuse a heuristically-cached dashboard
        # after an upgrade (assets are ?v= versioned, the document is not)
        return FileResponse(
            static_dir / "index.html", headers={"Cache-Control": "no-cache"}
        )

    @router.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(
            static_dir / "icons" / "favicon.svg", media_type="image/svg+xml"
        )

    @router.get("/remote", response_class=HTMLResponse)
    def remote_ear_page() -> FileResponse:
        # Phone-first capture surface. Oída serves the page but does not
        # configure or publish a machine-level remote-access service.
        return FileResponse(
            static_dir / "remote.html", headers={"Cache-Control": "no-cache"}
        )

    # ── the listening identity: data_dir()/LISTENING.md ──────────────────
    # Empty by default. This is an operator-authored perspective for model
    # attention and voice, not an evidence source or an enforceable covenant.

    @router.get("/listening")
    def listening_identity_status() -> dict[str, object]:
        try:
            return listening_identity_store.status()
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.put("/listening")
    def listening_identity_save(
        body: ListeningIdentitySaveRequest,
    ) -> dict[str, object]:
        try:
            listening_identity_store.save(
                body.text,
                expected_sha256=body.expected_sha256,
                expected_document_sha256=body.expected_document_sha256,
            )
        except ListeningIdentityConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        status = listening_identity_store.status()
        broadcaster.publish(
            "listening_identity_changed",
            {
                "filename": status["filename"],
                "active": status["active"],
                "sha256": status["sha256"],
            },
        )
        return status

    # ── the sovereignty layer: covenants (spec v1.3) ─────────────────────
    # Empty by default. Documents are plain local text under
    # data_dir()/covenants/; activating one turns the layer on for every
    # listen surface (dashboard, gateway, remote ear, MCP) until deactivated.

    @router.get("/covenant")
    def covenant_status() -> dict[str, object]:
        active = covenant_store.active()
        return {
            "active": active.to_dict() if active else None,
            "available": covenant_store.list(),
            "default": "no covenant — sovereignty is opted into, never imposed",
        }

    @router.get("/policy/external-file-memory")
    def external_file_memory(request: Request, audio_ms: int = Query(ge=1, le=60000)):
        """Admit only the policy side of a host's remembered external file pass.

        No source, account, model selector or credential crosses this boundary.
        A remote listener may retain the input and cannot implement local redaction.
        """
        ctx.require_local_admin(request)
        checker = covenant_store.engine()
        if background.config.incognito or covenant_store.active_name() and not checker:
            raise HTTPException(423, "External listening memory is unavailable")
        ref = None
        if checker:
            limit = checker.max_window_seconds()
            if (
                checker.refuse_source("file")
                or checker.refuse_quiet_hours()
                or checker.refuse_missing_consent()
                or checker.speech_privacy_rule()
                or (limit is not None and audio_ms > limit * 1000)
                or any(
                    rule["verb"] in {"do_not_retain", "do_not_reveal", "ignore", "coarsen"}
                    for rule in checker.covenant.rules
                )
            ):
                raise HTTPException(423, "Active covenant withholds external listening memory")
            ref = {"id": checker.covenant.id, "sha256": checker.covenant.sha256}
        return {
            "contract": "oida/external-file-memory/v1",
            "audio_ms": audio_ms,
            "allowed": True,
            "covenant": ref,
        }

    @router.get("/covenant/{name}")
    def covenant_read(name: str) -> dict[str, object]:
        text = covenant_store.read(name)
        if text is None:
            raise HTTPException(status_code=404, detail=f"no covenant named {name!r}")
        return {
            "name": name,
            "text": text,
            "parsed": parse_covenant(text, fallback_name=name).to_dict(),
        }

    @router.put("/covenant")
    def covenant_save(body: CovenantSaveRequest) -> dict[str, object]:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="a covenant needs a name")
        parsed = covenant_store.save(name, body.text)
        if body.activate:
            covenant_store.activate(name)
        broadcaster.publish(
            "covenant_changed", {"name": name, "active": covenant_store.active_name()}
        )
        return {
            "name": name,
            "parsed": parsed.to_dict(),
            "active": covenant_store.active_name(),
        }

    @router.post("/covenant/activate")
    def covenant_activate(body: CovenantActivateRequest) -> dict[str, object]:
        try:
            covenant_store.activate(body.name)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        broadcaster.publish(
            "covenant_changed",
            {"name": body.name, "active": covenant_store.active_name()},
        )
        active = covenant_store.active()
        return {"active": active.to_dict() if active else None}

    @router.delete("/covenant/{name}")
    def covenant_delete(name: str) -> dict[str, object]:
        removed = covenant_store.delete(name)
        if not removed:
            raise HTTPException(status_code=404, detail=f"no covenant named {name!r}")
        broadcaster.publish(
            "covenant_changed", {"name": None, "active": covenant_store.active_name()}
        )
        return {"deleted": name, "active": covenant_store.active_name()}

    @router.get("/api")
    def api_root() -> dict[str, object]:
        hidden_paths = {
            "/",
            "/api",
            "/docs",
            "/docs/oauth2-redirect",
            "/favicon.ico",
            "/openapi.json",
            "/redoc",
            "/static",
        }
        endpoints = sorted(
            {
                path
                for route in iter_routes(app.routes)
                if isinstance((path := getattr(route, "path", None)), str)
                and path not in hidden_paths
            }
        )
        return {
            "name": "oida",
            "legacy_name": "hmm, aear",
            "ok": True,
            "profile": config.profile,
            "docs": "/docs",
            "health": "/health",
            "endpoints": endpoints,
        }

    @router.get("/oida/status")
    def oida_status_endpoint() -> dict[str, object]:
        return {
            "name": "oida",
            "description": "Local open listening agent built from the oida daemon and AKOUO harness.",
            "profile": config.profile,
            "data_dir": str(config.data_dir),
            "sources": source_registry_dict(),
            "system_audio": system_audio_status_dict(),
            "background": background.status(),
            "akouo": akouo_manifest(),
            "raw_audio": upload_audio_status(background.config.upload_audio_retention),
            "model_policy": {
                "allow_hf_hub": config.allow_hf_hub,
                "hf_hub_offline": config.hf_hub_offline,
                "instruct_model": config.instruct_model,
                "thinking_model": config.thinking_model,
                "note": "Hub model IDs are refused unless OIDA_ALLOW_HF_HUB (legacy HMM_/AEAR_ALLOW_HF_HUB) is set and HF_HUB_OFFLINE is not enabled.",
            },
            "privacy_defaults": {
                "raw_audio_policy": "external_ref_for_files_temp_for_live_captures",
                "memory_save_by_default": False,
                "cloud_models_enabled": False,
                "conversation_remote_models_enabled": False,
                "generation_adapter_enabled": False,
                "generation_default_adapter": "prompt_only",
            },
        }


    return router, {"health": health, "warm_selection": warm_selection}
