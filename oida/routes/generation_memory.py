"""Generation handoff, QA/think/report, and Akousmata memory routes."""

from __future__ import annotations


from fastapi import APIRouter, HTTPException, Query

from harness.akouo.command import build_harness_output
from oida.retention import has_full_event, may_retain
from oida.akouo_skills import route_preset
from oida.listening import listening_event_dict
from oida.reasoning.audio_router import report_roles
from oida.routes.listening_plan import attach_plan_receipt, plan_for_report, validate_skills
from oida.reporting import forbidden_topics_for_text, qa, think
from oida.reportschema import dump_model
from oida.route_comparison import compare_route_events
from oida.routes.helpers import (
    _chunk_overlap,
    _privacy_mode,
    _require_existing_path,
)
from oida.routes.perception_policy import legacy_perception, legacy_report
from oida.routes.models import (
    specialist_listen,
    GenerationPromptRequest,
    GenerationRelistenRequest,
    HumanListeningRememberRequest,
    MemoryForgetRequest,
    MemoryRememberRequest,
    MemorySimilarRequest,
    QaRequest,
    ReportRequest,
    ThinkRequest,
)


def build_router(ctx) -> APIRouter:
    router = APIRouter()
    apply_current_conversation_covenant = ctx.apply_current_conversation_covenant
    background = ctx.background
    config = ctx.config
    covenant_store = ctx.covenant_store
    engine = ctx.engine
    generations = ctx.generations
    human_account_profile = ctx.human_account_profile
    memory = ctx.memory
    owner_journal = ctx.owner_journal
    prepare_covenant_perception = ctx.prepare_covenant_perception
    remember_event = ctx.remember_event

    def retain(mode):
        return may_retain(mode, covenant_store.engine(), incognito=background.config.incognito)

    def verified_event(supplied, *, transient=False):
        if not has_full_event(supplied):
            raise HTTPException(400, "A full listening event with explicit privacy is required")
        if supplied["privacy_mode"] == "incognito":
            if transient:
                # Pure, non-persisting transform. Never use this body as write authority.
                return apply_current_conversation_covenant(supplied)
            raise HTTPException(423, "Incognito listening cannot be remembered")
        known = ctx.find_listening_event(supplied["id"], include_conversations=False)
        if not known or not has_full_event(known) or any(
            supplied.get(key) != known.get(key)
            for key in ("created_at", "privacy_mode", "raw_audio_policy", "aggregate", "routes")
        ):
            raise HTTPException(409, "Listening unavailable or changed at this owner")
        if not retain(known["privacy_mode"]):
            raise HTTPException(423, "Memory withheld by current policy")
        return apply_current_conversation_covenant(known)

    @router.post("/generation/prompt")
    def generation_prompt_endpoint(req: GenerationPromptRequest) -> dict[str, object]:
        event = dict(req.event) if isinstance(req.event, dict) else None
        if event is None and isinstance(background.state.latest_event, dict):
            event = dict(background.state.latest_event)
        if event is None:
            raise HTTPException(
                status_code=400, detail="generation prompt requires a listening event"
            )
        try:
            event = verified_event(event, transient=True)
            return generations.create_prompt(
                event,
                allow_retention=retain(event.get("privacy_mode")),
                intent=req.intent,
                prompt=req.prompt,
                negative_prompt=req.negative_prompt,
                adapter=req.adapter,
                duration_s=req.duration_s,
                generate=req.generate,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/generation/history")
    def generation_history_endpoint(limit: int | None = 20) -> dict[str, object]:
        bounded_limit = max(1, min(100, int(limit or 20)))
        records = generations.list(limit=bounded_limit)
        return {
            "version": "0.1",
            "record_count": len(records),
            "adapter_default": "prompt_only",
            "raw_audio_policy": "Generation history stores derived prompts and external references only; raw audio is not copied.",
            "records": records,
        }

    @router.get("/generation/{generation_id}")
    def generation_get_endpoint(generation_id: str) -> dict[str, object]:
        try:
            return {"generation": generations.get(generation_id)}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/generation/relisten")
    def generation_relisten_endpoint(
        req: GenerationRelistenRequest,
    ) -> dict[str, object]:
        try:
            generation = generations.get(req.generation_id)
            preset = route_preset(req.route_preset)
            output_path = _require_existing_path(req.path)
            privacy_mode = _privacy_mode(req.privacy_mode)
            covenant_engine, passes, covenant_rules_applied, recheck = (
                prepare_covenant_perception(
                    output_path,
                    source_type="generated",
                    passes=preset.moss_passes,
                    consent_granted=req.consent_granted,
                )
            )
            covenant_withheld: list[dict[str, object]] = []
            validate_skills(req, preset.id)
            roles = report_roles(engine, passes)
            plan, modes = plan_for_report(req, preset)
            with engine.request_policy(
                listening_modes=modes,
                source_type="generated",
                stop_check=recheck,
                privacy_mode=privacy_mode,
                covenant_engine=covenant_engine,
                covenant_block=(
                    generation.get("source_event", {}).get("covenant")
                    if isinstance(generation.get("source_event"), dict)
                    and isinstance(
                        generation.get("source_event", {}).get("covenant"), dict
                    )
                    else None
                ),
            ) as audio_policy:
                perception = ctx.server.report(
                    engine,
                    str(output_path),
                    f"oida-generation-relisten-{preset.id}",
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
                perception_dict, command=preset.akouo_command, planned=plan
            )
            if covenant_engine is not None:
                command_output, claim_withheld = covenant_engine.redact_command_output(
                    command_output
                )
                covenant_withheld.extend(claim_withheld)
            event = listening_event_dict(
                perception_dict,
                command_output=command_output,
                route_preset_id=preset.id,
                enabled_skill_ids=req.enabled_skill_ids,
                disabled_skill_ids=req.disabled_skill_ids,
                privacy_mode=privacy_mode,
                raw_audio_policy="external_ref",
                listening_identity=audio_policy.listening_identity_block(passes),
                # Compared against event labels so an orientation cannot become
                # the account's title. Never stored: the block above is a digest.
                identity_text=audio_policy.listening_identity.text,
            )
            attach_plan_receipt(event, req, preset, roles, audio_policy)
            if covenant_engine is not None:
                event["covenant"] = covenant_engine.event_block(
                    rules_applied=covenant_rules_applied,
                    withheld=covenant_withheld,
                )
            event = memory.enrich_event(event)
            recheck()
            trace = None
            memory_refusal = (
                covenant_engine.forbids_retention("memory")
                if covenant_engine is not None
                else None
            )
            if req.remember and memory_refusal:
                event.setdefault("covenant", {}).setdefault("withheld", []).append(
                    {"rule": "do_not_retain", "subject": "memory", "count": 1}
                )
            elif req.remember and retain(privacy_mode):
                trace = memory.remember(
                    event,
                    tags=["generation", f"source-{generation.get('source_event_id')}"],
                )
                event.setdefault("memory", {})["saved_trace_id"] = trace["id"]
            route_comparison = compare_route_events(
                generation.get("source_event")
                if isinstance(generation.get("source_event"), dict)
                else {},
                event,
                signal_fields=None,
                min_abs_signal_delta=0.0,
                changed_only=False,
            )
            recheck()
            stored = generations.attach_relisten(
                req.generation_id,
                output_path=str(output_path),
                generated_event=event,
                route_comparison=route_comparison,
                persist=retain(privacy_mode) and not memory_refusal,
            )
            background.finish_action(event if retain(privacy_mode) and not memory_refusal else None)
            return {
                "generation": stored,
                "retention_allowed": retain(privacy_mode) and not memory_refusal,
                "trace": trace,
                "listening_event": event,
                "perception_report": perception_dict,
                "command_output": command_output,
                "route_comparison": route_comparison,
                "background": background.status(),
            }
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/qa")
    def qa_endpoint(req: QaRequest) -> dict[str, object]:
        if req.specialist:
            return specialist_listen(ctx, req, req.specialist, req.question)
        forbidden = forbidden_topics_for_text(req.question)
        if forbidden:
            return {
                "qa": {
                    "question": req.question,
                    "answer": "",
                    "reasoning_trace": None,
                    "thinking_budget": req.thinking_budget,
                },
                "forbidden_topics_triggered": forbidden,
            }
        try:
            with legacy_perception(ctx, req, "qa") as (path, *_):
                result, engine_result = qa(
                    engine,
                    path,
                    req.question,
                    req.thinking_budget,
                    context=req.context,
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "qa": dump_model(result),
            "engine": dump_model(engine_result),
            "forbidden_topics_triggered": [],
        }

    @router.post("/think")
    def think_endpoint(req: ThinkRequest) -> dict[str, object]:
        if req.specialist:
            return specialist_listen(ctx, req, req.specialist, req.instruction)
        forbidden = forbidden_topics_for_text(req.instruction)
        if forbidden:
            return {
                "qa": {
                    "question": req.instruction,
                    "answer": "",
                    "reasoning_trace": None,
                    "thinking_budget": req.thinking_budget,
                },
                "forbidden_topics_triggered": forbidden,
            }
        try:
            with legacy_perception(ctx, req, "think") as (path, *_):
                result, engine_result = think(
                    engine, path, req.instruction, req.thinking_budget
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "qa": dump_model(result),
            "engine": dump_model(engine_result),
            "forbidden_topics_triggered": [],
        }

    @router.post("/report")
    def report_endpoint(req: ReportRequest) -> dict[str, object]:
        if req.specialist:
            return specialist_listen(ctx, req, req.specialist, "Report observations, time references and uncertainty.")
        try:
            payload, _, identity = legacy_report(ctx, req, req.profile)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {**payload, "listening_identity": identity}

    @router.get("/memory")
    def memory_list_endpoint(
        q: str | None = None,
        tag: str | None = None,
        source_kind: str | None = None,
        route: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int | None = None,
    ) -> dict[str, object]:
        traces = memory.list(
            q,
            tag=tag,
            source_kind=source_kind,
            route=route,
            since=since,
            until=until,
            limit=limit,
        )
        return {
            "version": "0.1",
            "trace_count": len(traces),
            "raw_audio_policy": "Saved traces keep derived data; raw audio is only saved or referenced according to each trace.audioPolicy.",
            "traces": traces,
        }

    @router.get("/memory/export")
    def memory_export_endpoint(
        q: str | None = None,
        tag: str | None = None,
        source_kind: str | None = None,
        route: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int | None = None,
    ) -> dict[str, object]:
        return memory.export_json(
            query=q,
            tag=tag,
            source_kind=source_kind,
            route=route,
            since=since,
            until=until,
            limit=limit,
        )

    @router.get("/memory/trace/{trace_id}")
    def memory_trace_endpoint(trace_id: str, offset: int | None = Query(None, ge=0), limit: int = Query(4096, ge=1, le=4096), sha256: str | None = None) -> dict[str, object]:
        try:
            trace = memory.get(trace_id)
            from oida.reasoning.evidence import covenant_blocks_untyped_prose
            if background.config.incognito or covenant_blocks_untyped_prose((apply_current_conversation_covenant(trace)).get("covenant")):
                raise HTTPException(423, "Current policy prevents trace expansion")
            if offset is not None:
                from oida.listening_response import result_page
                return result_page(trace, offset=offset, limit=limit, expected_sha256=sha256)
            return {"trace": trace, "similar": memory.similar_to_trace(trace_id)}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/memory/remember")
    def memory_remember_endpoint(req: MemoryRememberRequest) -> dict[str, object]:
        event = verified_event(dict(req.event))
        return remember_event(
            event,
            user_notes=req.user_notes,
            human_listener_id=req.human_listener_id,
            human_display_name=req.human_display_name,
            tags=req.tags,
        )

    @router.post("/memory/human-listening")
    def memory_human_listening_endpoint(
        req: HumanListeningRememberRequest,
    ) -> dict[str, object]:
        if not retain("saved"):
            raise HTTPException(423, "Memory withheld by current policy")
        from oida.akousma_bridge import build_human_response_akousma, persist_akousma

        store = None
        try:
            import akousma

            store = akousma.AkousmataStore()
            machine = store.get(req.machine_akousma_id)
            if not isinstance(machine, dict):
                raise KeyError(req.machine_akousma_id)
            if akousma.record_class(machine) not in {"agent", "hybrid", "plural_other"}:
                raise ValueError(
                    "the response target must be a machine or machine-involved listening record"
                )
            human_profile = human_account_profile(
                req.human_listener_id,
                req.human_display_name,
            )
            human = build_human_response_akousma(
                machine,
                req.machine_akousma_id,
                req.note,
                listener_id=human_profile["listener_id"],
                display_name=human_profile["display_name"] or None,
                privacy=human_profile["privacy"],
            )
            human_akousma_id = persist_akousma(human, store=store)
            owner_journal.record_reference(human_akousma_id, record=human)
            return {
                "machine_akousma_id": req.machine_akousma_id,
                "human_akousma_id": human_akousma_id,
                "record_class": "human",
                "heard_claimed": False,
            }
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="machine Akousmata record not found"
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            if store is not None:
                store.close()

    @router.post("/memory/forget")
    def memory_forget_endpoint(req: MemoryForgetRequest) -> dict[str, object]:
        try:
            return memory.forget(req.trace_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/memory/similar")
    def memory_similar_endpoint(req: MemorySimilarRequest) -> dict[str, object]:
        limit = max(1, min(25, int(req.limit or 5)))
        try:
            if req.trace_id:
                similar = memory.similar_to_trace(req.trace_id, limit=limit)
            elif req.event:
                similar = memory.similar_to_event(dict(req.event), limit=limit)
            else:
                raise ValueError("memory similarity requires event or trace_id")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"version": "0.1", "similar": similar}


    return router
