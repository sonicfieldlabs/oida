"""Native system-audio, raw-audio, acoustic-system, AKOÚŌ, metrics, and live routes."""

from __future__ import annotations


import jsonschema
from fastapi import APIRouter, File, Form, HTTPException, UploadFile

from harness.akouo.command import build_harness_output
from harness.akouo.loader import AkouoLoader
from harness.akouo.routing import available_harness_controls, evidence_level_for_path, routing_plan
from oida.acoustic_system import acoustic_system_manifest
from oida.akouo_skills import akouo_manifest, route_preset
from oida.contracts import audio_segment_from_path, source_for_path
from oida.listening import listening_event_dict
from oida.metrics import process_metrics
from oida.native_temp_audio import (
    apply_native_temp_audio_retention_after_analysis,
    cleanup_native_system_audio_temp_files,
    native_system_audio_temp_status,
)
from oida.raw_audio import cleanup_upload_audio_files, upload_audio_status
from oida.reporting import ALL_MOSS_PASSES
from oida.routes.helpers import (
    _capture_direction,
    _chunk_overlap,
    _privacy_mode,
    _require_existing_path,
    save_upload,
)
from oida.routes.models import (
    AkouoHarnessRequest,
    LiveCaptureRequest,
    LiveSessionRequest,
    LiveStartRequest,
    NativeSystemAudioAnalyzeRequest,
    NativeSystemAudioCleanupRequest,
    RawAudioWipeRequest,
)
from oida.source_routes import (
    native_system_audio_route_manifest,
    normalize_system_audio_source_route,
    system_audio_source_label,
)


def build_router(ctx) -> APIRouter:
    router = APIRouter()
    analyze_capture = ctx.analyze_capture
    background = ctx.background
    broadcaster = ctx.broadcaster
    config = ctx.config
    covenant_store = ctx.covenant_store
    engine = ctx.engine
    enrich_music_id = ctx.enrich_music_id
    live = ctx.live
    memory = ctx.memory

    @router.post("/native/system-audio/analyze")
    def native_system_audio_analyze_endpoint(
        req: NativeSystemAudioAnalyzeRequest,
    ) -> dict[str, object]:
        try:
            preset = route_preset(req.route_preset)
            path = _require_existing_path(req.path)
            covenant_engine = covenant_store.engine()
            covenant_rules_applied: list[str] = []
            covenant_withheld: list[dict[str, object]] = []
            passes = list(preset.moss_passes)
            if covenant_engine is not None:
                refusal = (
                    covenant_engine.refuse_source("system_output")
                    or covenant_engine.refuse_quiet_hours()
                )
                if refusal:
                    broadcaster.publish(
                        "listen_withheld",
                        {
                            "covenant": covenant_engine.covenant.id,
                            "rule": refusal,
                            "source": "system_output",
                        },
                    )
                    raise HTTPException(
                        status_code=423,
                        detail=f"withheld under covenant {covenant_engine.covenant.id}: {refusal}",
                    )
                passes, pass_rules = covenant_engine.filter_passes(passes)
                covenant_rules_applied.extend(pass_rules)
            source_route = normalize_system_audio_source_route(req.source_route)
            source_label = system_audio_source_label(req.source_label, source_route)
            source = source_for_path(
                path,
                source_type="system_output",
                label=source_label,
                device_id=str(source_route.get("route_id") or ""),
                platform=str(source_route.get("platform") or ""),
                details={
                    "source_route": source_route,
                    "capture_scope": source_route.get("capture_scope"),
                    "capture_adapter": source_route.get("adapter"),
                },
            )
            segment = audio_segment_from_path(
                path,
                source=source,
                privacy_mode=_privacy_mode(req.privacy_mode),
                ephemeral=True,
                metadata={
                    "source_adapter": "macos-screencapturekit-system-audio",
                    "raw_audio_policy": "temp",
                    "capture_duration_s": req.duration_s,
                    "capture_direction": req.capture_direction,
                    "capture_trigger": req.capture_trigger,
                    "analysis_user_initiated": True,
                    "source_route": source_route,
                    "capture_scope": source_route.get("capture_scope"),
                    "model_input_policy": source_route.get("model_input_policy"),
                    "claim_limits": source_route.get("claim_limits"),
                },
            )
            broadcaster.publish(
                "listen_started",
                {
                    "path": str(path),
                    "route_preset": preset.id,
                    "source": "system-audio",
                },
            )
            with engine.request_policy(
                privacy_mode=_privacy_mode(req.privacy_mode),
                covenant_engine=covenant_engine,
            ) as audio_policy:
                perception = ctx.server.report(
                    engine,
                    str(path),
                    "oida-native-system-audio",
                    passes=passes,
                    chunk_seconds=config.moss_chunk_seconds,
                    overlap_seconds=_chunk_overlap(config),
                )
            perception_dict = ctx.server.report_to_dict(perception)
            if covenant_engine is not None:
                perception_dict, perception_withheld = (
                    covenant_engine.redact_perception(perception_dict)
                )
                covenant_withheld.extend(perception_withheld)
            command_output = build_harness_output(
                perception_dict, command=preset.akouo_command
            )
            if covenant_engine is not None:
                command_output, claim_withheld = covenant_engine.redact_command_output(
                    command_output
                )
                covenant_withheld.extend(claim_withheld)
            event = listening_event_dict(
                perception_dict,
                command_output=command_output,
                segment=segment,
                route_preset_id=preset.id,
                enabled_skill_ids=req.enabled_skill_ids,
                disabled_skill_ids=req.disabled_skill_ids,
                privacy_mode=_privacy_mode(req.privacy_mode),
                raw_audio_policy="temp",
                listening_identity=audio_policy.listening_identity_block(passes),
                # Compared against event labels so an orientation cannot become
                # the account's title. Never stored: the block above is a digest.
                identity_text=audio_policy.listening_identity.text,
            )
            song_identity_withheld = None
            if (
                req.song_id
                and preset.id == "music"
                and covenant_engine is not None
                and covenant_engine.forbids_song_identity()
            ):
                song_identity_withheld = f"Song identity withheld under covenant {covenant_engine.covenant.id}."
                covenant_withheld.append(
                    {"rule": "do_not_reveal", "subject": "song-identity", "count": 1}
                )
            enrich_music_id(
                event,
                path,
                preset_id=preset.id,
                requested=req.song_id,
                withheld_reason=song_identity_withheld,
            )
            if req.capture_direction or req.duration_s or req.capture_trigger:
                event["capture"] = {
                    "direction": _capture_direction(req.capture_direction or "past"),
                    "seconds": req.duration_s,
                    "trigger": req.capture_trigger or "native-listener",
                }
            memory_retention_rule = (
                covenant_engine.forbids_retention("memory")
                if covenant_engine is not None
                else None
            )
            if req.remember and memory_retention_rule:
                covenant_rules_applied.append("do_not_retain:memory")
                covenant_withheld.append(
                    {"rule": "do_not_retain", "subject": "memory", "count": 1}
                )
            if covenant_engine is not None:
                event["covenant"] = covenant_engine.event_block(
                    rules_applied=covenant_rules_applied, withheld=covenant_withheld
                )
            event = memory.enrich_event(event)
            trace = None
            if (
                req.remember
                and not memory_retention_rule
                and _privacy_mode(req.privacy_mode) != "incognito"
            ):
                trace = memory.remember(event, tags=["native-system-audio"])
                event.setdefault("memory", {})["saved_trace_id"] = trace["id"]
            background.finish_action(event)
            broadcaster.publish(
                "listen_completed",
                {"listening_event": event, "route_preset": preset.id},
            )
            retention_cleanup = apply_native_temp_audio_retention_after_analysis(
                background.config.native_temp_audio_retention,
                path,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "path": str(path),
            "raw_audio_policy": "temp",
            "retention": "temporary local WAV generated by the native system-output tap",
            "retention_policy": background.config.native_temp_audio_retention,
            "retention_cleanup": retention_cleanup,
            "retention_status": retention_cleanup["status"],
            "source_route": source_route,
            "trace": trace,
            "listening_event": event,
            "perception_report": perception_dict,
            "command_output": command_output,
            "background": background.status(),
        }

    @router.get("/native/system-audio/routes")
    def native_system_audio_routes_endpoint() -> dict[str, object]:
        return native_system_audio_route_manifest()

    @router.get("/native/system-audio/temp")
    def native_system_audio_temp_endpoint() -> dict[str, object]:
        return native_system_audio_temp_status(
            background.config.native_temp_audio_retention
        )

    @router.post("/native/system-audio/cleanup")
    def native_system_audio_cleanup_endpoint(
        req: NativeSystemAudioCleanupRequest,
    ) -> dict[str, object]:
        cleanup = cleanup_native_system_audio_temp_files(
            background.config.native_temp_audio_retention,
            delete_all=req.delete_all,
            dry_run=req.dry_run,
            max_age_hours=req.max_age_hours,
            max_files=req.max_files,
        )
        return {**cleanup, "background": background.status()}

    @router.get("/raw-audio/status")
    def raw_audio_status_endpoint() -> dict[str, object]:
        return upload_audio_status(background.config.upload_audio_retention)

    @router.post("/raw-audio/wipe")
    def raw_audio_wipe_endpoint(req: RawAudioWipeRequest) -> dict[str, object]:
        cleanup = cleanup_upload_audio_files(
            background.config.upload_audio_retention,
            delete_all=req.delete_all,
            dry_run=req.dry_run,
            max_age_hours=req.max_age_hours,
            max_files=req.max_files,
            include_legacy=req.include_legacy,
        )
        return {**cleanup, "background": background.status()}

    @router.get("/acoustic-system")
    def acoustic_system_endpoint() -> dict[str, object]:
        return acoustic_system_manifest()

    @router.get("/akouo/modes")
    def akouo_modes_endpoint() -> dict[str, object]:
        loader = AkouoLoader()
        controls = available_harness_controls()
        controls["akouo_root"] = str(loader.root)
        controls["schemas_available"] = loader.schemas_dir.exists()
        controls["skills_available"] = loader.skills_dir.exists()
        return controls

    @router.get("/akouo/skills")
    def akouo_skills_endpoint() -> dict[str, object]:
        return akouo_manifest()

    @router.get("/akouo/presets")
    def akouo_presets_endpoint() -> dict[str, object]:
        manifest = akouo_manifest()
        return {
            "version": manifest["version"],
            "route_presets": manifest["route_presets"],
        }

    @router.get("/akouo/schema")
    def akouo_schema_endpoint() -> dict[str, object]:
        manifest = akouo_manifest()
        return {
            "version": manifest["version"],
            "schemas": manifest["schemas"],
            "valid": manifest["valid"],
            "errors": manifest["errors"],
        }

    @router.post("/akouo/route")
    def akouo_route_endpoint(req: AkouoHarnessRequest) -> dict[str, object]:
        try:
            return routing_plan(
                req.path,
                command=req.command,
                evidence_level=evidence_level_for_path(req.path),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/akouo/listen")
    def akouo_listen_endpoint(req: AkouoHarnessRequest) -> dict[str, object]:
        try:
            with engine.request_policy(
                privacy_mode="ephemeral",
                covenant_engine=covenant_store.engine(),
            ) as audio_policy:
                perception = ctx.server.report(engine, req.path, "akouo")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        perception_dict = ctx.server.report_to_dict(perception)
        try:
            command_output = build_harness_output(
                perception_dict,
                command=req.command,
                mode=req.mode,
                question=req.question,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if req.validate_output:
            try:
                AkouoLoader().validate("command-output", command_output)
            except jsonschema.ValidationError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"command output failed AKOUO schema validation: {exc.message}",
                ) from exc
            except (ValueError, FileNotFoundError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "perception_report": perception_dict,
            "command_output": command_output,
            "selected_output": (command_output.get("outputs") or [None])[0],
            "listening_identity": audio_policy.listening_identity_block(
                ALL_MOSS_PASSES
            ),
        }

    @router.get("/metrics/process")
    def process_metrics_endpoint() -> dict[str, object]:
        return process_metrics()

    @router.post("/live/start")
    def live_start_endpoint(req: LiveStartRequest) -> dict[str, object]:
        status = live.start(
            req.ring_seconds,
            req.vad_threshold_dbfs,
            source_type=req.source_type,
            source_label=req.source_label,
            device_id=req.device_id,
        )
        background.set_active_live_session(str(status["session_id"]))
        return status

    @router.post("/live/ingest")
    def live_ingest_endpoint(
        session_id: str = Form(...), file: UploadFile = File(...)
    ) -> dict[str, object]:
        try:
            live.ensure_active(session_id)
            saved = save_upload(file)
            return live.ingest_saved_upload(session_id, saved)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/live/capture")
    def live_capture_endpoint(req: LiveCaptureRequest) -> dict[str, object]:
        try:
            capture = (
                live.capture_window(
                    req.session_id, end_seconds=req.end_seconds, seconds=req.seconds
                )
                if req.end_seconds is not None
                else live.capture_last(req.session_id, req.seconds)
            )
            if not req.analyze:
                return capture
            analyzed = analyze_capture(
                capture,
                req.route_preset,
                privacy_mode="ephemeral",
                enabled_skill_ids=req.enabled_skill_ids,
                disabled_skill_ids=req.disabled_skill_ids,
                song_id=req.song_id,
            )
            return analyzed
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/live/status")
    def live_status_endpoint(req: LiveSessionRequest) -> dict[str, object]:
        try:
            return live.status(req.session_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/live/signal/{session_id}")
    def live_signal_endpoint(session_id: str, bands: int = 14) -> dict[str, object]:
        try:
            return live.signal_snapshot(session_id, bands=bands)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/live/stop")
    def live_stop_endpoint(req: LiveSessionRequest) -> dict[str, object]:
        try:
            status = live.stop(req.session_id)
            if background.state.active_live_session_id == req.session_id:
                background.set_active_live_session(None)
            return status
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc


    return router
