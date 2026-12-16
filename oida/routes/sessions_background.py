"""Sources, system-audio status, background capture/history, and session routes."""

from __future__ import annotations


from typing import Literal

from fastapi import APIRouter, HTTPException, Query

from oida.privacy import redact_event_audio_for_policy
from oida.routes.models import (
    BackgroundCaptureRequest,
    BackgroundConfigRequest,
    BackgroundHistoryArchiveRequest,
    BackgroundHistoryBatchPinRequest,
    BackgroundHistoryClearRequest,
    BackgroundHistoryPinRequest,
    CaptureRequestBody,
    CaptureRequestClaimBody,
    EventRenameRequest,
    SessionCreateRequest,
    SessionRenameRequest,
)
from oida.sources import source_registry_dict
from oida.system_audio import system_audio_status_dict


def build_router(ctx) -> APIRouter:
    router = APIRouter()
    analyze_capture = ctx.analyze_capture
    apply_current_conversation_covenant = ctx.apply_current_conversation_covenant
    background = ctx.background
    broadcaster = ctx.broadcaster
    covenant_store = ctx.covenant_store
    find_listening_event = ctx.find_listening_event
    live = ctx.live
    memory = ctx.memory
    remember_event = ctx.remember_event

    @router.get("/sources")
    def sources_endpoint() -> dict[str, object]:
        return source_registry_dict()

    @router.get("/system-audio/status")
    def system_audio_status_endpoint() -> dict[str, object]:
        return system_audio_status_dict()

    @router.get("/background/status")
    def background_status_endpoint() -> dict[str, object]:
        return background.status()

    @router.post("/background/capture-request")
    def background_capture_request_endpoint(
        req: CaptureRequestBody,
    ) -> dict[str, object]:
        request = background.request_capture(
            seconds=req.seconds,
            route_preset=req.route_preset,
            direction=req.direction,
            source=req.source,
            enabled_skill_ids=req.enabled_skill_ids,
            song_id=req.song_id,
        )
        broadcaster.publish("capture_requested", request)
        return {"capture_request": request, "background": background.status()}

    @router.post("/background/capture-request/claim")
    def background_capture_request_claim_endpoint(
        req: CaptureRequestClaimBody,
    ) -> dict[str, object]:
        request = background.claim_capture_request(req.id)
        if request:
            broadcaster.publish("capture_claimed", request)
        return {"capture_request": request, "claimed": bool(request)}

    @router.post("/background/capture-request/cancel")
    def background_capture_request_cancel_endpoint(
        req: CaptureRequestClaimBody,
    ) -> dict[str, object]:
        request = background.cancel_capture_request(req.id)
        if request:
            broadcaster.publish("capture_cancelled", request)
        return {"cancelled": bool(request), "capture_request": request}

    @router.get("/listening/results/{identifier}")
    def retained_result_endpoint(
        identifier: str,
        offset: int = Query(0, ge=0),
        limit: int = Query(4096, ge=1, le=4096),
        sha256: str | None = None,
        response_mode: Literal["page", "summary"] = "page",
    ):
        from oida.listening_response import compact_listening_result, result_page
        from oida.reasoning.evidence import covenant_blocks_untyped_prose
        event = find_listening_event(identifier)
        if event is None:
            raise HTTPException(404, "No retained listening result")
        event = apply_current_conversation_covenant(event)
        if background.config.incognito or event.get("privacy_mode") == "incognito" or covenant_blocks_untyped_prose(event.get("covenant")):
            raise HTTPException(423, "Current privacy or covenant prevents whole-result expansion")
        from oida.specialists.observations import disclose

        event = disclose(event, covenant_store.engine)
        event = redact_event_audio_for_policy(event, str(event.get("raw_audio_policy") or "external_ref"))
        if response_mode == "summary":
            if offset or limit != 4096 or sha256 is not None:
                raise HTTPException(422, "Pagination parameters require page mode")
            projected = compact_listening_result(event)["listening_event"]
            return {"response_mode": "summary", "listening_event": projected}
        try:
            return result_page(event, offset=offset, limit=limit, expected_sha256=sha256)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/background/history")
    def background_history_endpoint(
        route: str | None = None,
        source_type: str | None = None,
        raw_audio_policy: str | None = None,
        privacy_mode: str | None = None,
        q: str | None = None,
        rerunnable: bool | None = None,
        limit: int | None = None,
    ) -> dict[str, object]:
        return background.filtered_history(
            route=route,
            source_type=source_type,
            raw_audio_policy=raw_audio_policy,
            privacy_mode=privacy_mode,
            q=q,
            rerunnable=rerunnable,
            limit=limit,
        )

    @router.get("/sessions")
    def sessions_endpoint() -> dict[str, object]:
        return background.sessions()

    @router.post("/sessions")
    def session_create_endpoint(req: SessionCreateRequest) -> dict[str, object]:
        session = background.create_session(req.name)
        broadcaster.publish(
            "session_changed", {"action": "created", "session": session}
        )
        return {"session": session, **background.sessions()}

    @router.post("/sessions/{session_id}/activate")
    def session_activate_endpoint(session_id: str) -> dict[str, object]:
        try:
            session = background.activate_session(session_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"unknown listening session: {session_id}"
            ) from exc
        broadcaster.publish(
            "session_changed", {"action": "activated", "session": session}
        )
        return {"session": session, **background.sessions()}

    @router.patch("/sessions/{session_id}")
    def session_rename_endpoint(
        session_id: str, req: SessionRenameRequest
    ) -> dict[str, object]:
        try:
            session = background.rename_session(session_id, req.name)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"unknown listening session: {session_id}"
            ) from exc
        broadcaster.publish(
            "session_changed", {"action": "renamed", "session": session}
        )
        return {"session": session, **background.sessions()}

    @router.patch("/sessions/{session_id}/events/{event_id}")
    def session_event_rename_endpoint(
        session_id: str, event_id: str, req: EventRenameRequest
    ) -> dict[str, object]:
        try:
            event = background.rename_event(session_id, event_id, req.title)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"unknown listening result: {event_id}"
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        broadcaster.publish(
            "session_changed",
            {
                "action": "event_renamed",
                "session_id": session_id,
                "listening_event": event,
            },
        )
        return {"listening_event": event, **background.sessions()}

    @router.delete("/sessions/{session_id}/events/{event_id}")
    def session_event_delete_endpoint(
        session_id: str, event_id: str
    ) -> dict[str, object]:
        try:
            event = background.delete_event(session_id, event_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"unknown listening result: {event_id}"
            ) from exc
        broadcaster.publish(
            "session_changed",
            {
                "action": "event_deleted",
                "session_id": session_id,
                "listening_event": event,
            },
        )
        return {"deleted": True, "listening_event": event, **background.sessions()}

    @router.post("/sessions/{session_id}/remember")
    def session_remember_endpoint(session_id: str) -> dict[str, object]:
        events = background.session_events(session_id)
        if not events:
            raise HTTPException(
                status_code=404,
                detail=f"listening session has no stored results: {session_id}",
            )
        remembered = []
        for event in events:
            remembered.append(
                remember_event(
                    dict(event), tags=[f"session:{session_id}", "listening-session"]
                )
            )
        return {
            "session_id": session_id,
            "remembered_count": len(remembered),
            "trace_ids": [item["trace"]["id"] for item in remembered],
            "akousma_ids": [
                item["akousma_id"] for item in remembered if item.get("akousma_id")
            ],
            "shared_errors": [
                item["shared_error"] for item in remembered if item.get("shared_error")
            ],
        }

    @router.post("/sessions/{session_id}/archive")
    def session_archive_endpoint(session_id: str) -> dict[str, object]:
        try:
            session = background.archive_session(session_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"unknown listening session: {session_id}"
            ) from exc
        broadcaster.publish(
            "session_changed", {"action": "archived", "session": session}
        )
        return {"session": session, **background.sessions()}

    @router.post("/sessions/{session_id}/restore")
    def session_restore_endpoint(session_id: str) -> dict[str, object]:
        try:
            session = background.restore_session(session_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"unknown archived session: {session_id}"
            ) from exc
        broadcaster.publish(
            "session_changed", {"action": "restored", "session": session}
        )
        return {"session": session, **background.sessions()}

    @router.delete("/sessions/{session_id}")
    def session_delete_endpoint(session_id: str) -> dict[str, object]:
        try:
            session = background.delete_session(session_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"unknown listening session: {session_id}"
            ) from exc
        broadcaster.publish(
            "session_changed", {"action": "deleted", "session": session}
        )
        return {"deleted": True, "session": session, **background.sessions()}

    @router.get("/background/history/export")
    def background_history_export_endpoint() -> dict[str, object]:
        return background.export_history()

    @router.post("/background/history/pin")
    def background_history_pin_endpoint(
        req: BackgroundHistoryPinRequest,
    ) -> dict[str, object]:
        try:
            return background.set_pinned_event(req.event_id, pinned=req.pinned)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"recent event is not available: {req.event_id}"
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/background/history/batch-pin")
    def background_history_batch_pin_endpoint(
        req: BackgroundHistoryBatchPinRequest,
    ) -> dict[str, object]:
        try:
            return background.set_pinned_events(req.event_ids, pinned=req.pinned)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/background/history/archive")
    def background_history_archive_endpoint(
        req: BackgroundHistoryArchiveRequest,
    ) -> dict[str, object]:
        return background.archive_history(event_ids=req.event_ids, label=req.label)

    @router.post("/background/history/clear")
    def background_history_clear_endpoint(
        req: BackgroundHistoryClearRequest,
    ) -> dict[str, object]:
        return background.clear_history(keep_pinned=req.keep_pinned)

    @router.post("/background/config")
    def background_config_endpoint(req: BackgroundConfigRequest) -> dict[str, object]:
        return background.update_config(dict(req.updates))

    @router.post("/background/pause")
    def background_pause_endpoint() -> dict[str, object]:
        return background.pause()

    @router.post("/background/resume")
    def background_resume_endpoint() -> dict[str, object]:
        return background.resume()

    @router.post("/background/capture")
    def background_capture_endpoint(req: BackgroundCaptureRequest) -> dict[str, object]:
        try:
            action_id = background.begin_action("capture")
            session_id = req.session_id or background.state.active_live_session_id
            if not session_id:
                raise ValueError(
                    "no active live session is available for background capture"
                )
            seconds = (
                req.seconds
                if req.seconds is not None
                else background.config.default_capture_seconds
            )
            preset_id = req.route_preset or background.config.default_route_preset
            capture = live.capture_last(session_id, seconds)
            analyzed = analyze_capture(
                capture,
                preset_id,
                privacy_mode="incognito"
                if background.config.incognito
                else "ephemeral",
                enabled_skill_ids=req.enabled_skill_ids,
                disabled_skill_ids=req.disabled_skill_ids,
                song_id=req.song_id,
            )
            event = (
                analyzed.get("listening_event")
                if isinstance(analyzed.get("listening_event"), dict)
                else None
            )
            trace = None
            should_remember = (
                req.remember or background.config.save_events_by_default
            ) and not background.config.incognito
            if should_remember and event:
                retention_checker = covenant_store.engine()
                memory_refusal = (
                    retention_checker.forbids_retention("memory")
                    if retention_checker is not None
                    else None
                )
                if memory_refusal:
                    event.setdefault("covenant", {}).setdefault("withheld", []).append(
                        {"rule": "do_not_retain", "subject": "memory", "count": 1}
                    )
                else:
                    trace = memory.remember(event, tags=["background-capture"])
                    event.setdefault("memory", {})["saved_trace_id"] = trace["id"]
            return {
                "action_id": action_id,
                **analyzed,
                "trace": trace,
                "background": background.status(),
            }
        except (RuntimeError, ValueError) as exc:
            background.fail_action(str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc


    return router
