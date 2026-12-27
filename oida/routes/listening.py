"""Listening options, listen-event, gateway listen/window/harness, remote listen, and rerun routes."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

import jsonschema
from fastapi import APIRouter, File, Form, HTTPException, UploadFile

from akousma.resource_admission import admission_status
from harness.akouo.command import build_harness_output, local_claims
from harness.akouo.loader import AkouoLoader
from harness.akouo.routing import available_harness_controls
from harness.types import LISTENING_MODES
from oida.retention import may_retain
from oida.akouo_skills import akouo_manifest, route_preset
from oida.config import REPO_ROOT, uploads_dir
from oida.contracts import audio_segment_from_path, source_for_path
from oida.dsp import audio_info, inspection_scope
from oida.engine_base import EngineUnavailable
from oida.gateway import GATEWAY_CONTRACT, decision_first_refusal, harness_host_perception
from oida.listening import listening_event_dict
from oida.memory import earworm_context_for_event
from oida.operation_control import checkpoint
from oida.reasoning.audio_router import report_roles
from oida.reasoning.audio_selection import (
    resolve as resolve_audio_model,
    selector as audio_selector,
    selected_audio_model,
    use_audio_model,
)
from oida.reasoning.contracts import ModelRole
from oida.reasoning.model_catalog import find_model_spec
from oida.route_comparison import compare_route_events
from oida.routes.helpers import (
    _audio_source_type,
    _capture_info,
    _chunk_overlap,
    _privacy_mode,
    _raw_audio_policy,
    _require_existing_path,
    _rerun_path,
    _rerun_segment,
    _validated_location,
    cleanup_failed_upload,
    dispatch_deadline,
    pass_limits,
)
from oida.routes.listening_plan import attach_plan_receipt, plan_for_report, validate_skills
from oida.routes.models import (
    GatewayHarnessRequest,
    GatewayListenRequest,
    GatewayWindowRequest,
    ListenEventRequest,
    ListenEventRerunRequest,
)
from oida.speech_privacy import SpeechRefusal, screen
from oida.routes.perception_policy import (
    check_window, dispatch_guard, measured_seconds, require_current, save_admitted_upload, stream_duration,
)


def _listening_source(req):
    if req.source_type == "daw_bus" and getattr(req, "_daw_authorized", False):
        return "daw_bus"
    return _audio_source_type(req.source_type)


def build_router(ctx) -> tuple[APIRouter, dict[str, Any]]:
    router = APIRouter()
    LOGGER = ctx.logger
    app = ctx.app
    audio_settings = ctx.audio_settings
    background = ctx.background
    broadcaster = ctx.broadcaster
    config = ctx.config
    covenant_store = ctx.covenant_store
    current_listening_identity_snapshot = ctx.current_listening_identity_snapshot
    engine = ctx.engine
    engine_status = ctx.engine_status
    enrich_music_id = ctx.enrich_music_id
    evidence_manifest = ctx.evidence_manifest
    human_account_profile = ctx.human_account_profile
    memory = ctx.memory
    moss_model_descriptors = ctx.moss_model_descriptors
    operations = ctx.operations
    owner_journal = ctx.owner_journal
    prepare_covenant_perception = ctx.prepare_covenant_perception
    reasoning_budget = ctx.reasoning_budget
    reasoning_settings = ctx.reasoning_settings
    remember_event = ctx.remember_event

    def retain(mode, checker=None):
        return may_retain(mode, checker, incognito=background.config.incognito) and may_retain(
            mode, covenant_store.engine()
        )

    resolve_moss_model = ctx.resolve_moss_model
    specialists = ctx.specialists
    from oida.specialists.catalog import SpecialistCatalog
    specialist_catalog = SpecialistCatalog(specialists)

    def audio_health() -> dict:
        from oida.audio_decisions import health

        return {**health(), "settings": audio_settings.read()}

    def _with_auto_route(presets: list[dict], decisions: dict) -> list[dict]:
        """The route the audio chooses, offered beside the fixed ones while its model answers."""
        if not decisions.get("configured"):
            return presets
        basic = next((p for p in presets if p.get("id") == "basic"), {})
        offered = {
            "auto": (
                "Auto",
                "An audio decision model hears the excerpt first and chooses the route: music, "
                "field, signal for confident noise or tones (no model pass), or basic. Speech is "
                "heard on the general route, never transcribed.",
            ),
            "auto-speech": (
                "Auto, with speech",
                "As Auto, and a speaking excerpt takes the voice route, which transcribes it.",
            ),
        }
        return [
            *presets,
            *(
                {
                    **basic,
                    "id": key,
                    "name": name,
                    "description": description,
                    "enabled_by_default": bool(decisions.get("available")),
                    "decided_by": decisions.get("model"),
                    "pass_roles": None,
                }
                for key, (name, description) in offered.items()
            ),
        ]

    def validate_listening_selection(
        model_id,
        listening_mode,
        audio_model=None,
        route_preset_id="basic",
        explicit_passes=None,
    ):
        if listening_mode is not None and listening_mode not in LISTENING_MODES:
            raise HTTPException(400, "Unknown AKOÚŌ listening modality")
        if listening_mode == "agent-native-listening":
            raise HTTPException(400, "Agent-native listening requires its dedicated gateway route")
        dsp_preset = False
        if route_preset_id not in {"auto", "auto-speech"}:
            try:
                preset = route_preset(route_preset_id)
                # Signal and extended spectrum need no installed model. A
                # pass override of [] on a model route remains a deployment
                # preflight, as used by existing clients.
                dsp_preset = not preset.moss_passes and not explicit_passes
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        if audio_model is not None:
            if model_id is not None:
                raise HTTPException(400, "Choose model_id or audio_model, not both")
            try:
                spec = resolve_audio_model(audio_model)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            # An Auto decision and a covenant can change the passes. Validate
            # their roles from actual recipes once both are known.
            if spec.provider_id != "oida_moss" or dsp_preset:
                return None
            model_id = spec.id
        if model_id is None:
            return None
        resolved = resolve_moss_model(model_id)
        if config.profile == "stub" or resolved is None:
            raise HTTPException(400, "Selected audio model is unavailable")
        if (
            config.profile != "cuda-server"
            and not (Path(resolved) / "config.json").is_file()
        ):
            raise HTTPException(400, "Selected audio model is not installed locally")
        return resolved

    def validate_pass_roles(roles):
        selection = selected_audio_model()
        if selection is None or not roles:
            return
        spec = resolve_audio_model(selection)
        missing = set(roles.values()).difference(spec.roles)
        if missing:
            raise HTTPException(
                400, "Selected model does not support listening roles: " + ", ".join(sorted(missing))
            )
        if spec.provider_id != "oida_moss":
            try:
                settings = reasoning_settings.load()
                for role in sorted(set(roles.values())):
                    engine._assignment(settings, ModelRole(role))
            except (ValueError, EngineUnavailable) as exc:
                raise HTTPException(400, str(exc)) from exc

    @router.get("/listening/options")
    def listening_options():
        return _listening_options(admission_status())

    def _listening_options(snapshot):
        models = []
        seen = set()
        descriptors = moss_model_descriptors()
        for item in descriptors:
            metadata = item.metadata
            key = Path(str(metadata.get("path") or item.id)).name
            if key in seen:
                continue
            seen.add(key)
            checkpoint_meta = next(
                (
                    d.metadata
                    for d in descriptors
                    if d.metadata.get("description")
                    and Path(str(d.metadata.get("path", ""))).name == key
                ),
                {},
            )
            models.append(
                dict(
                    id=item.id,
                    name=f"Configured local · {key}",
                    capabilities=item.capabilities,
                    description=checkpoint_meta.get(
                        "description", "Local audio understanding model"
                    ),
                    size_gb=checkpoint_meta.get("size_gb"),
                    installed=bool(metadata.get("installed")),
                    configured=bool(metadata.get("configured")),
                    loaded=bool(metadata.get("loaded")),
                    available=config.profile != "stub"
                    and bool(metadata.get("available")),
                    qualification_level="local_runtime_detected",
                )
            )
        from oida.reasoning.model_catalog import MODEL_SPECS, describe_audio
        from oida.reasoning.contracts import ProviderLocality

        # Preserve legacy IDs while advertising the equivalent explicit selector.
        for row in models:
            spec = find_model_spec("oida_moss", row["id"])
            if spec is not None and not spec.selectable:
                row.update(
                    available=False,
                    qualification_level="experimental_unqualified",
                    unavailable_reason="Model runtime qualification pending",
                )
            if spec is not None and spec.selectable:
                row["audio_model"] = audio_selector(spec).model_dump()
                row["catalogued"] = True
            target = resolve_moss_model(row["id"])
            if target and target in {config.instruct_model, config.thinking_model}:
                row["configured"] = True
            describe_audio(row, spec, snapshot, profile=config.profile, local_target=target)
        configured = reasoning_settings.load()
        budget_enabled = reasoning_budget.config.enabled
        import sys

        is_mac = sys.platform == "darwin"
        for spec in MODEL_SPECS:
            if (
                spec.provider_id
                not in {
                    "google",
                    "alibaba",
                    "local_audio",
                    "stepfun",
                    "groq",
                    "oida_moss",
                }
                or not spec.audio_transport
            ):
                continue
            if (
                spec.id in seen
                or spec.name in seen
                or (
                    spec.provider_id == "oida_moss"
                    and any(m.get("id") == spec.id for m in models)
                )
            ):
                continue
            provider = configured.providers.get(spec.provider_id)
            has_cred = bool(provider and provider.credential_ref)
            probed = engine.is_model_probed(spec.provider_id, spec.id)
            prov_enabled = bool(provider and provider.enabled)
            local_target = (
                resolve_moss_model(spec.id) if spec.provider_id == "oida_moss" else None
            )
            local_installed = bool(
                local_target and (Path(local_target) / "config.json").is_file()
            )
            local_loaded = bool(local_target) and any(
                descriptor.metadata.get("loaded")
                and Path(str(descriptor.metadata.get("path", ""))).name
                == Path(local_target).name
                for descriptor in descriptors
            )

            code = "unverified"
            if spec.integration_status == "experimental_bridge_required":
                avail = False
                code = "adapter_required"
                unavail_reason = "An audio input and text response bridge must be qualified locally."
            elif not spec.selectable:
                avail = False
                unavail_reason = "Adapter or model runtime qualification pending"
            elif local_installed and config.profile != "stub":
                avail = True
                unavail_reason = None
            elif (
                spec.provider_id in {"local_audio", "oida_moss"}
                or spec.locality == ProviderLocality.LOCAL
            ):
                if spec.provider_id == "oida_moss" and not local_installed:
                    avail = False
                    code = "not_installed"
                    unavail_reason = "The local checkpoint is not installed."
                elif is_mac and "macos-mps" not in spec.platforms and any(
                    p in spec.platforms
                    for p in ("linux-cuda12", "cuda-sglang", "linux-cuda-sglang")
                ):
                    avail = False
                    code = "unsupported_platform"
                    unavail_reason = "Requires dedicated Linux/CUDA host running SGLang; unsupported on macOS MPS"
                else:
                    avail = False
                    unavail_reason = "Local deployment qualification pending"
            elif not budget_enabled:
                avail = False
                code = "trial_disabled"
                unavail_reason = "Cloud listening trial is not enabled"
            elif not prov_enabled:
                avail = False
                code = "provider_disabled"
                unavail_reason = f"{spec.provider_id} provider is disabled"
            elif has_cred is False:
                avail = False
                code = "credential_missing"
                unavail_reason = f"{spec.provider_id} API key is not configured"
            elif not probed:
                avail = False
                code = "probe_pending"
                unavail_reason = "Model probe pending"
            else:
                avail = True
                unavail_reason = None

            models.append(
                dict(
                    id=audio_selector(spec).deployment_id,
                    name=(
                        spec.name
                        + (
                            " · registered ID / local checkpoint"
                            if local_installed
                            else " · pinned Hugging Face revision"
                        )
                    )
                    if spec.provider_id == "oida_moss" and "/" in spec.id
                    else spec.name,
                    audio_model=audio_selector(spec).model_dump(),
                    capabilities=spec.capabilities,
                    description=spec.notes or "Registered audio deployment",
                    installed=local_installed
                    if spec.locality == ProviderLocality.LOCAL
                    else None,
                    loaded=local_loaded,
                    available=avail,
                    catalogued=True,
                    configured=(
                        local_target in {config.instruct_model, config.thinking_model}
                    )
                    if spec.provider_id == "oida_moss"
                    else prov_enabled,
                    reachable=None,  # A past probe is not a current reachability check.
                    inference_tested=probed,
                    unavailable_reason=unavail_reason,
                    qualification_level="local_runtime_detected"
                    if local_installed and avail
                    else spec.integration_status,
                    license=spec.license,
                    revision=spec.revision,
                    sample_rate_hz=spec.sample_rate_hz,
                    input_representation={
                        "sample_rate_hz": spec.sample_rate_hz,
                        "channels": None,
                        "status": "unverified_provider_preprocessing",
                    },
                )
            )
            describe_audio(models[-1], spec, snapshot, profile=config.profile,
                           local_target=local_target,
                           refusal=None if avail else (code, unavail_reason))
        from akouo_contract.listening_tasks import compound_listening_routes

        import os
        from oida.specialist_contract import MAX_SPECIALISTS, SPECIALIST_TASKS

        engine_info = engine_status()
        engine_info["available_models"] = [
            {k: v for k, v in item.items() if k != "path"}
            for item in engine_info["available_models"]
        ]
        return dict(
            models=models,
            engine=engine_info,
            specialist_tasks=specialist_catalog.options(snapshot),
            processing_handoff=bool(os.getenv("OIDA_GERM_URL") and os.getenv("OIDA_GERM_OUTPUT_ROOT")),
            specialist_registry={
                "contract": "oida/listening-specialists/v1",
                "tasks": SPECIALIST_TASKS,
                "max_tasks": MAX_SPECIALISTS,
                "evaluations": ["speech_quality", "aesthetics"],
            },
            compound_routes=compound_listening_routes(),
            route_presets=_with_auto_route(
                [{**preset, "pass_roles": report_roles(engine, preset["moss_passes"])}
                 for preset in akouo_manifest()["route_presets"]],
                decisions := audio_health(),
            ),
            audio_decisions=decisions,
            controls=available_harness_controls(),
            # A caller may bound a listening's model passes; the ranges a request accepts.
            pass_limits={"max_new_tokens": [16, 4096], "thinking_budget": [0, 4096]},
            # What a host may state in a decision's circuit context beyond the first contract.
            circuit_context=["used"],
        )

    @router.get("/capabilities")
    def model_capabilities():
        snapshot = admission_status()
        options = _listening_options(snapshot)
        return dict(
            contract="listening-stack/capability-catalog/v1",
            owner="oida",
            legacy_models=options["models"],
            specialist_tasks=options["specialist_tasks"],
            deployments=app.state.model_deployments.catalog(),
            admission=snapshot,
            legacy_policy="Existing model settings preserved; catalog availability is not deployment validation",
        )

    def speech_policy(req):
        try:
            checker = covenant_store.engine(override_name=req.covenant)
        except FileNotFoundError as exc:
            raise HTTPException(400, str(exc)) from exc
        if req.covenant:
            active = covenant_store.engine()
            if active and active.speech_privacy_rule() and active.covenant != checker.covenant:
                raise HTTPException(423, "Cannot override active speech screening")
        if not checker or not checker.speech_privacy_rule():
            return None
        # Existing source gates still precede even local speech detection.
        if (
            checker.refuse_source(req.source_type)
            or checker.refuse_quiet_hours()
            or checker.refuse_missing_consent(consent_granted=req.consent_granted)
        ):
            raise HTTPException(423, "Source withheld before speech screening")
        return checker

    def speech_refusal(req, checker, category):
        checkpoint(seal=True)
        result = decision_first_refusal(
            perception_path="oida_owned",
            source_type=_listening_source(req),
            refusal=checker.speech_privacy_rule(),
            refusal_category=category,
            covenant_engine=checker,
            remember=bool(getattr(req, "remember", False))
            and req.privacy_mode != "incognito"
            and not getattr(req, "ephemeral_delivery", False)
            and not background.config.incognito,
        )
        if record_id := result["route_outcome"]["memory"]["akousma_id"]:
            owner_journal.record_reference(record_id, record=result["decision_record"])
            result["akousma_id"] = record_id
        if retain(req.privacy_mode, checker):
            broadcaster.publish("listen_decided", {"route_outcome": result["route_outcome"]})
        return result

    def screened_listen(req, listen):
        checker = speech_policy(req)
        if checker is None:
            return listen(req)
        # An owner path can change. Screen one bounded in-memory snapshot and
        # materialize only cleared bytes, including for aperture preparation.
        try:
            path = _require_existing_path(req.path)
            with path.open("rb") as source:
                raw = source.read(64 * 1024**2 + 1)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, "Cannot open the requested audio input") from exc
        if len(raw) > 64 * 1024**2:
            return speech_refusal(req, checker, "detector_unavailable")
        digest = hashlib.sha256(raw).hexdigest()
        if req.expected_source_sha256 and req.expected_source_sha256 != digest:
            raise HTTPException(409, "Retained excerpt content changed")
        if checker.max_window_seconds() is not None or req.source_admission:
            from io import BytesIO

            seconds = stream_duration(BytesIO(raw))
            check_window(checker, seconds)
            if req.source_admission:
                try:
                    req.source_admission.check_policy(
                        req.source_type, "not_stored" if req.raw_audio_policy == "not_stored" else "temp"
                    )
                    req.source_admission.check_duration(seconds)
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
        try:
            screen(raw)
        except SpeechRefusal as exc:
            return speech_refusal(req, checker, exc.category)
        checkpoint()
        with TemporaryDirectory(prefix="screened-", dir=config.data_dir) as folder:
            frozen = Path(folder) / "input.wav"
            frozen.write_bytes(raw)
            bound = req.model_copy(
                update={
                    "path": str(frozen),
                    "expected_source_sha256": digest,
                    "source_label": req.source_label or path.name,
                    "raw_audio_policy": "not_stored"
                    if req.raw_audio_policy == "not_stored"
                    else "temp",
                }
            )
            bound._speech_screening = checker.covenant.sha256
            return listen(bound)

    @router.post("/listen-event")
    def listen_event_endpoint(req: ListenEventRequest) -> dict[str, object]:
        if req.aperture is not None:
            raise HTTPException(400, "Use the gateway for portable aperture requests")
        return screened_listen(req, execute_listen_event)

    def execute_listen_event(
        req: ListenEventRequest, *, file_window=None, native_analysis=None, original_answers=None,
        owner_capture=None,
    ) -> dict[str, object]:
        from oida.engine_base import use_listening_model

        if req.passes is not None and len(set(req.passes)) != len(req.passes):
            raise HTTPException(400, "Duplicate explicit pass")
        if req.visual and (len(req.specialist_tasks)!=1 or req.specialist_tasks[0] not in {"omni_3b","omni_7b"}):
            raise HTTPException(400,"Select one local Omni deployment for an explicit visual reference")
        if len(req.specialist_tasks) != len(set(req.specialist_tasks)):
            raise HTTPException(400, "Duplicate specialist task")
        if set(req.specialist_deployments) - set(req.specialist_tasks):
            raise HTTPException(
                400, "A specialist deployment names a task that was not selected"
            )
        model = validate_listening_selection(
            req.model_id,
            req.listening_mode,
            req.audio_model,
            req.route_preset,
            explicit_passes=req.passes,
        )
        validate_skills(req, req.route_preset)
        selection = req.audio_model
        if selection is None and model is not None:
            # A known legacy checkpoint must also override global provider
            # assignments. Keep custom, uncatalogued local paths compatible.
            spec = find_model_spec("oida_moss", model)
            if spec and spec.selectable and spec.integration_status != "configured_alias":
                selection = audio_selector(spec)
        with use_listening_model(model), use_audio_model(selection):
            return run_listen_event(
                req, file_window=file_window, native_analysis=native_analysis, original_answers=original_answers,
                owner_capture=owner_capture,
            )

    @inspection_scope()
    def run_listen_event(
        req: ListenEventRequest, *, file_window=None, native_analysis=None, original_answers=None,
        owner_capture=None,
    ) -> dict[str, object]:
        covenant_engine = None

        def publish(name, payload):
            if not getattr(req, "ephemeral_delivery", False) and retain(req.privacy_mode, covenant_engine):
                broadcaster.publish(name, payload)

        try:
            checkpoint()
            path = _require_existing_path(req.path)
            if req.expected_source_sha256:
                from oida.pass_provenance import audio_fingerprint

                if (
                    audio_fingerprint(Path(path))["sha256"]
                    != req.expected_source_sha256
                ):
                    raise ValueError("Retained excerpt content changed")
            privacy_mode = _privacy_mode(req.privacy_mode)
            source_type = _listening_source(req)
            raw_audio_policy = _raw_audio_policy(
                req.raw_audio_policy
                or (
                    "temp"
                    if source_type in {"live_input", "system_output", "buffer"}
                    else "external_ref"
                )
            )
            if req.source_admission is not None:
                req.source_admission.check_policy(source_type, raw_audio_policy)
            capture_info = _capture_info(req)
            location = _validated_location(req.location)
            if (req.listening_access is None) != (req.spectral_request is None):
                raise ValueError(
                    "listening_access and spectral_request must be supplied together"
                )

            # The sovereignty layer (spec v1.3): empty by default; the active
            # covenant — or one pinned by name on this request — gates what is
            # listened to, revealed, and retained BEFORE any audio decision model
            # or perception pass touches the excerpt.
            try:
                covenant_engine = covenant_store.engine(override_name=req.covenant)
            except FileNotFoundError as exc:
                raise ValueError(str(exc)) from exc
            recheck = dispatch_guard(
                covenant_store, covenant_engine, path, source_type, req.consent_granted,
                override_name=req.covenant,
            )
            covenant_rules_applied: list[str] = []
            covenant_withheld: list[dict[str, object]] = []
            if covenant_engine is not None:
                refusal = (
                    covenant_engine.refuse_source(source_type)
                    or covenant_engine.refuse_quiet_hours()
                    or covenant_engine.refuse_missing_consent(
                        consent_granted=bool(getattr(req, "consent_granted", False))
                    )
                )
                if refusal:
                    publish(
                        "listen_withheld",
                        {
                            "covenant": covenant_engine.covenant.id,
                            "rule": refusal,
                            "source": source_type,
                        },
                    )
                    raise HTTPException(
                        status_code=423,
                        detail=f"withheld under covenant {covenant_engine.covenant.id}: {refusal}",
                    )
                if (
                    covenant_engine.speech_privacy_rule()
                    and req._speech_screening != covenant_engine.covenant.sha256
                ):
                    raise HTTPException(423, "Speech screening policy changed before listening")
                max_window = covenant_engine.max_window_seconds()
                if max_window is not None:
                    info = audio_info(path)
                    actual_seconds = (
                        float(info.get("durationSeconds") or 0.0)
                        if isinstance(info, dict)
                        else 0.0
                    )
                    if not 0 < actual_seconds <= max_window:
                        publish(
                            "listen_withheld",
                            {
                                "covenant": covenant_engine.covenant.id,
                                "rule": f"max_window:{max_window:g}",
                                "source": source_type,
                            },
                        )
                        raise HTTPException(
                            status_code=423,
                            detail=(
                                f"withheld under covenant {covenant_engine.covenant.id}: "
                                f"the supplied audio must already be bounded to {max_window:g} seconds or less"
                            ),
                        )
                if capture_info and capture_info.get("seconds") is not None:
                    clamped, window_rule = covenant_engine.clamp_window(
                        float(capture_info["seconds"])
                    )
                    if window_rule:
                        capture_info["seconds"] = clamped
                        covenant_rules_applied.append(f"max_window:{float(clamped):g}")
                location, location_withheld = covenant_engine.apply_location(location)
                covenant_withheld.extend(location_withheld)
                if covenant_engine.forbids_retention("raw-audio"):
                    if raw_audio_policy in {"saved", "external_ref"}:
                        target_policy = (
                            "temp"
                            if source_type in {"live_input", "system_output", "buffer"}
                            else "not_stored"
                        )
                        raw_audio_policy = _raw_audio_policy(target_policy)
                        covenant_rules_applied.append("do_not_retain:raw-audio")

            # The source declaration can be stricter than the covenant.
            # Auto hears audio too, so both limits apply before route selection.
            if req.source_admission is not None:
                req.source_admission.check_policy(source_type, raw_audio_policy)
                req.source_admission.check_duration(measured_seconds(path))

            from oida.audio_decisions import for_listening
            from oida.stage_timing import stage

            allow_speech_for_decision = bool(req.allow_speech_route) and not (
                covenant_engine is not None and covenant_engine.forbids_speech()
            )
            requested_for_decision = (
                "auto"
                if (
                    req.route_preset == "auto-speech"
                    and covenant_engine is not None
                    and covenant_engine.forbids_speech()
                )
                else req.route_preset
            )
            recheck()
            with stage("audio_decision"):
                audio_route = for_listening(
                    requested_for_decision,
                    path,
                    audio_settings,
                    allow_speech=allow_speech_for_decision,
                )
            if audio_route is not None:
                recheck()
            if covenant_engine and covenant_engine.speech_privacy_rule():
                if audio_route and audio_route.get("kind") == "speech":
                    return speech_refusal(req, covenant_engine, "withhold_speech_privacy")
                covenant_rules_applied.append(covenant_engine.speech_privacy_rule())
            if covenant_engine is not None and audio_route is not None:
                audio_route, audio_route_withheld = covenant_engine.redact_audio_route(
                    audio_route
                )
                covenant_withheld.extend(audio_route_withheld)
            preset = route_preset(
                audio_route["preset"]
                if audio_route is not None and audio_route.get("applied")
                else req.route_preset
            )
            passes = (
                list(req.passes) if req.passes is not None else list(preset.moss_passes)
            )
            if covenant_engine is not None:
                passes, pass_rules = covenant_engine.filter_passes(passes)
                covenant_rules_applied.extend(pass_rules)

            validate_skills(req, preset.id)
            roles = report_roles(engine, passes)
            validate_pass_roles(roles)
            metadata: dict[str, object] = {"raw_audio_policy": raw_audio_policy}
            if file_window is not None:
                metadata["file_window"] = file_window
            if req.live_session_id is not None and req.live_start_seconds is not None:
                metadata["live_window"] = dict(
                    session_id=req.live_session_id,
                    start_seconds=req.live_start_seconds,
                    duration_seconds=req.capture_seconds,
                    clock="session captured-audio time; not wall-clock",
                )
            if capture_info:
                metadata["capture"] = capture_info
            if location:
                metadata["location"] = location
            from oida.stage_timing import stage

            capture_options = owner_capture.source_options(req, metadata) if owner_capture else {}
            with stage("prepare_segment"):
                segment = audio_segment_from_path(
                    path,
                    source=source_for_path(
                        path,
                        source_type=source_type,
                        label=req.source_label,
                        device_id=req.device_id,
                        **capture_options,
                    ),
                    privacy_mode=privacy_mode,
                    ephemeral=raw_audio_policy in {"temp", "not_stored"},
                    captured_at=req.source_admission.source_time
                    if req.source_admission
                    else None,
                    metadata=metadata,
                )
            plan, modes = plan_for_report(req, preset)
            if req.source_admission is not None:
                # Covenants may narrow retention after the first policy check.
                req.source_admission.check_policy(source_type, raw_audio_policy)
                segment.source.details["source_admission"] = (
                    req.source_admission.receipt(segment)
                )
            apparatus_decision = None
            if req.spectral_request is not None:
                try:
                    from oida.apparatus_gate import gate_spectral_request
                    from oida.apparatus_evidence import EvidenceUnavailable
                    from oida.reporting import prepare_report_bindings

                    apparatus_decision = gate_spectral_request(
                        path,
                        req.listening_access,
                        req.spectral_request,
                        evidence_manifest=evidence_manifest,
                        prepare_bindings=lambda source: prepare_report_bindings(
                            engine, str(path), passes, source, config.moss_chunk_seconds
                        ),
                    )
                except (ImportError, FileNotFoundError, StopIteration) as exc:
                    raise HTTPException(
                        503,
                        "Apparatus contracts unavailable; install compatible packaged dependencies",
                    ) from exc
                except EvidenceUnavailable as exc:
                    raise HTTPException(503, str(exc)) from exc
                if retain(privacy_mode, covenant_engine):
                    owner_journal.save(
                        "apparatus_decision",
                        apparatus_decision["decision"]["id"],
                        apparatus_decision,
                    )
                publish(
                    "listen_decided", {"apparatus_decision": apparatus_decision}
                )
                if not apparatus_decision["measurement_permitted"]:
                    raise HTTPException(
                        status_code=409,
                        detail={"apparatus_decision": apparatus_decision},
                    )
            publish(
                "listen_started",
                {"path": str(path), "route_preset": preset.id, "source": source_type},
            )
            from contextlib import nullcontext
            from oida.input_binding import enforce_input_bindings

            binding_guard = (
                enforce_input_bindings(apparatus_decision["execution_bindings"])
                if apparatus_decision and apparatus_decision.get("execution_bindings")
                else nullcontext()
            )
            focus = req.focus_question or ""
            if req.context_refs:
                if privacy_mode == "incognito":
                    raise ValueError("Incognito refuses retained account context")
                notes = [ctx.retained_account(ref) for ref in req.context_refs]
                focus += (
                    "\nPrior accounts (model interpretations, not ground truth):\n"
                    + json.dumps(notes, ensure_ascii=False)
                )
            with (
                binding_guard,
                engine.request_policy(
                    privacy_mode=privacy_mode,
                    covenant_engine=covenant_engine,
                    source_type=source_type,
                    allow_external_source=req.allow_external_audio,
                    allow_external_speech=req.allow_external_speech,
                    allow_external_text=req.allow_external_text,
                    allow_external_memory=req.allow_external_memory,
                    includes_memory=bool(req.context_refs),
                    stop_check=recheck,
                    deadline=dispatch_deadline(passes),
                    focus=focus,
                    listening_modes=modes,
                    limits=pass_limits(req),
                ) as audio_policy,
            ):
                from oida.specialists.dispatch import interpret

                recheck()
                with stage("interpret"):
                    perception, interpretation_status = interpret(
                        engine,
                        str(path),
                        "oida",
                        passes=passes,
                        partial=bool(req.specialist_tasks),
                        report_fn=ctx.server.report,
                        chunk_seconds=config.moss_chunk_seconds,
                        overlap_seconds=_chunk_overlap(config),
                    )
            origin = metadata.get("file_window") or metadata.get("live_window") or {
                "start_seconds": 0, "clock": "source asset time"
            }
            if req.specialist_tasks:
                recheck()
            with stage("specialists"):
                specialist_evidence = (
                    specialists.execute(
                        path,
                        req.specialist_tasks,
                        asset_id=segment.id,
                        original_answers=original_answers,
                        source_offset_seconds=origin["start_seconds"],
                        covenant=covenant_engine,
                        source_sha256=segment.data_ref.sha256,
                        deep_options=dict(hop=req.hop_seconds,vectors=req.vectors,spatial=req.spatial,
                            question=req.focus_question,visual=req.visual.model_dump() if req.visual else None),
                        speech_options={
                            "vad": req.speech_vad,
                            "alignment": req.speech_alignment,
                            "language": req.speech_language,
                            "task": req.speech_task,
                        },
                        deployments=req.specialist_deployments,
                    )
                    if req.specialist_tasks
                    else []
                )
            for lane in specialist_evidence:
                lane["time_origin"] = origin
            checkpoint()
            recheck()
            current_checker = covenant_engine
            perception_dict = ctx.server.report_to_dict(perception)
            if covenant_engine is not None:
                perception_dict, perception_withheld = (
                    covenant_engine.redact_perception(perception_dict)
                )
                covenant_withheld.extend(perception_withheld)
            command_output = build_harness_output(
                perception_dict, command=preset.akouo_command, planned=plan, mode=req.listening_mode
            )
            if covenant_engine is not None:
                command_output, claim_withheld = covenant_engine.redact_command_output(
                    command_output
                )
                covenant_withheld.extend(claim_withheld)
            event = listening_event_dict(
                perception_dict,
                command_output=command_output,
                segment=owner_capture.live_segment if owner_capture and owner_capture.live_segment else segment,
                route_preset_id=preset.id,
                enabled_skill_ids=req.enabled_skill_ids,
                disabled_skill_ids=req.disabled_skill_ids,
                privacy_mode=privacy_mode,
                raw_audio_policy=raw_audio_policy,
                listening_identity=audio_policy.listening_identity_block(passes),
                # Compared against event labels so an orientation cannot become
                # the account's title. Never stored: the block above is a digest.
                identity_text=audio_policy.listening_identity.text,
            )
            attach_plan_receipt(event, req, preset, roles, audio_policy)
            if specialist_evidence:
                event["specialist_evidence"] = specialist_evidence
                event["listening_task_status"] = [
                    dict(task="dsp", status="complete"),
                    interpretation_status,
                ]
            if apparatus_decision is not None:
                event["apparatus_decision"] = apparatus_decision
            if audio_route is not None:
                # What the audio decision model said and the route it chose (typed inferred).
                event["audio_route"] = audio_route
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
            if req.song_id and preset.id == "music":
                recheck()
                if privacy_mode == "incognito" or background.config.incognito:
                    song_identity_withheld = "Song identity withheld during private listening."
            enrich_music_id(
                event,
                path,
                preset_id=preset.id,
                requested=req.song_id,
                withheld_reason=song_identity_withheld,
            )
            if capture_info:
                event["capture"] = capture_info
            if location:
                event["location"] = location
            if covenant_engine is not None:
                event["covenant"] = covenant_engine.event_block(
                    rules_applied=covenant_rules_applied, withheld=covenant_withheld
                )
            if apparatus_decision and apparatus_decision.get("measurement_permitted"):
                refreshed = gate_spectral_request(
                    path,
                    req.listening_access,
                    req.spectral_request,
                    evidence_manifest=evidence_manifest,
                    prepare_bindings=lambda source: prepare_report_bindings(
                        engine, str(path), passes, source, config.moss_chunk_seconds
                    ),
                )
                if retain(privacy_mode, covenant_engine):
                    owner_journal.save(
                        "apparatus_decision", refreshed["decision"]["id"], refreshed
                    )
                if not refreshed["measurement_permitted"] or refreshed.get(
                    "execution_bindings"
                ) != apparatus_decision.get("execution_bindings"):
                    raise HTTPException(
                        409,
                        "Apparatus approval or prepared input changed during execution",
                    )
            if native_analysis is not None:
                native_analysis["recheck"]()
                from oida.station_aperture import receipt

                event["acoustics"] = receipt(native_analysis)
            checkpoint(seal=True)
            with stage("memory_similarity"):
                event = memory.enrich_event(event)
            recheck()
            if owner_capture:
                owner_capture.finish(ctx, event, current_checker)
            if getattr(req, "ephemeral_delivery", False) or not retain(privacy_mode, current_checker):
                background.finish_action(None)
            else:
                background.finish_action(event)
                publish(
                    "listen_completed",
                    {"listening_event": event, "route_preset": preset.id},
                )
        except ValueError as exc:
            publish("listen_failed", {"detail": str(exc)})
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "listening_event": event,
            "retention_allowed": retain(privacy_mode, current_checker) and not getattr(req, "ephemeral_delivery", False),
            "perception_report": perception_dict,
            "command_output": command_output,
            "background": background.status()
            if getattr(req, "response_mode", "summary") == "full"
            else {},
        }

    @router.post("/gateway/listen")
    def gateway_listen_endpoint(req: GatewayListenRequest) -> dict[str, object]:
        if req.route_preset == "agent-native" and req.declared_circuit is not None:
            raise HTTPException(400, "A declared circuit accompanies ordinary listening routes")
        if req.route_preset == "agent-native":
            if req.audio_model is not None:
                raise HTTPException(
                    400,
                    "Native listening requires its own observable input binding; audio_model is unsupported",
                )
            if req.aperture is not None:
                raise HTTPException(
                    400,
                    "Portable apertures accompany ordinary listening routes; the native route uses native_options",
                )
            from oida.agent_native import NativeRequest

            if req.source_type != "file" or req.native_options is None:
                raise HTTPException(
                    400, "Agent-native requires a file and explicit native_options"
                )
            payload = dict(req.native_options)
            if (
                req.covenant is not None
                or req.source_admission is not None
                or req.listening_access is not None
                or req.spectral_request is not None
            ):
                raise HTTPException(
                    400,
                    "Native files use the active covenant and owner-resolved evidence",
                )
            memory = payload.get("memory", "none")
            if req.remember != (memory != "none") or req.retain_library_audio != (
                memory == "record_audio"
            ):
                raise HTTPException(
                    400, "Gateway memory flags must match native_options.memory"
                )
            if req.ephemeral_delivery and memory != "none":
                raise HTTPException(
                    400, "Ephemeral delivery refuses native persistence"
                )
            if (
                req.privacy_mode == "incognito"
                and payload.get("memory", "none") != "none"
            ):
                raise HTTPException(423, "Incognito refuses native persistence")
            if ("consent_granted" in payload
                    and payload["consent_granted"] is not req.consent_granted):
                raise HTTPException(400, "Conflicting native consent declarations")
            payload.update(
                consent_granted=req.consent_granted,
                path=req.path,
                operation_id=req.operation_id or payload.get("operation_id"),
            )
            try:
                native_request = NativeRequest.model_validate(payload)
            except ValueError as exc:
                raise HTTPException(400, "Invalid native options") from exc
            return ctx.native_listen(native_request)
        return operations.run(
            req.operation_id,
            timed(lambda: screened_listen(req, gateway_listen_impl)),
            deadline_at=checked_deadline(req.deadline_at),
        )

    @router.post("/gateway/listen-window")
    def gateway_window_endpoint(req: GatewayWindowRequest) -> dict[str, object]:
        def execute_window():
            from oida.audio_window import audio_window

            validate_listening_selection(
                req.model_id,
                req.listening_mode,
                req.audio_model,
                req.route_preset,
                explicit_passes=req.passes,
            )
            if (
                req.source_type != "file"
                or req.source_admission is not None
                or req.spectral_request is not None
                or req.listening_access is not None
            ):
                raise HTTPException(
                    400, "File windows accept ordinary uploaded-file listening only"
                )
            if req.expected_source_sha256:
                from oida.pass_provenance import audio_fingerprint

                if (
                    audio_fingerprint(Path(req.path))["sha256"]
                    != req.expected_source_sha256
                ):
                    raise HTTPException(409, "Retained excerpt content changed")
            ctx.source_preflight("file", req.seconds, req.route_preset, req.remember, req.consent_granted)
            checker = speech_policy(req)
            admitted = covenant_store.engine(override_name=req.covenant)
            require_current(covenant_store, admitted, "file", req.consent_granted, override_name=req.covenant)
            check_window(admitted, req.seconds)
            path = _require_existing_path(req.path)
            try:
                with audio_window(
                    path,
                    start_seconds=req.start_seconds,
                    seconds=req.seconds,
                    temp_dir=config.data_dir / "source-capture-temp",
                    wav_subtype=req.wav_subtype,
                    screen=screen if checker else None,
                ) as (window, metadata):
                    require_current(
                        covenant_store, admitted, "file", req.consent_granted, override_name=req.covenant
                    )
                    check_window(admitted, metadata["duration_seconds"])
                    if (
                        req.expected_source_sha256
                        and metadata["source_sha256"] != req.expected_source_sha256
                    ):
                        raise HTTPException(409, "Retained excerpt content changed")
                    request = GatewayListenRequest.model_validate(
                        {
                            **req.model_dump(
                                exclude={
                                    "wav_subtype",
                                    "start_seconds",
                                    "seconds",
                                    "expected_source_sha256",
                                }
                            ),
                            "path": str(window),
                            "raw_audio_policy": "not_stored"
                            if req.ephemeral_delivery
                            else "temp",
                            "source_label": req.source_label or path.name,
                            "capture_seconds": metadata["duration_seconds"],
                            "capture_direction": "past",
                            "capture_trigger": "manual-file-window",
                        }
                    )
                    if checker:
                        request._speech_screening = checker.covenant.sha256
                    if req.library_parent_sound_id:
                        # Preserve the caller's sound reference alongside the independently
                        # measured bytes even when no extra Library copy is retained.
                        metadata = {**metadata, "declared_parent_sound_id": req.library_parent_sound_id}
                    return gateway_listen_impl(request, file_window=metadata)
            except SpeechRefusal as exc:
                return speech_refusal(req, checker, exc.category)
            except (ValueError, RuntimeError) as exc:
                raise HTTPException(400, str(exc)) from exc

        return operations.run(
            req.operation_id, timed(execute_window), deadline_at=checked_deadline(req.deadline_at)
        )

    def timed(callback):
        """Run a listening and return where its time went beside its result."""
        from oida import stage_timing

        def run():
            with stage_timing.collecting() as summary:
                result = callback()
                timings = summary()
            if not isinstance(result, dict):
                return result
            value = {**result, "timings": timings}
            if value.get("response_mode") == "summary":
                from oida.listening_response import bounded_acknowledgement
                return bounded_acknowledgement(value)
            return value

        return run

    def checked_deadline(value):
        """A deadline must lie in the future and within four hours; anything else is refused."""
        if value is None:
            return None
        remaining = value - time.time()
        if remaining <= 0:
            from oida.operation_control import DeadlineReached

            raise DeadlineReached("operation deadline already passed; nothing was started")
        if remaining > 4 * 3600:
            raise HTTPException(400, "deadline_at must be within four hours")
        return value

    def gateway_listen_impl(
        req: GatewayListenRequest, *, file_window=None
    ) -> dict[str, object]:
        if req.declared_circuit is not None:
            from oida.akousma_bridge import declared_circuit_errors

            if not req.remember or req.privacy_mode == "incognito":
                raise HTTPException(400, "A declared circuit is written with a remembered record")
            errors = declared_circuit_errors(req.declared_circuit)
            if errors:
                raise HTTPException(422, "Declared circuit refused: " + "; ".join(errors[:5]))
        if req.aperture is None:
            return gateway_listen_prepared(req, file_window=file_window)
        from oida.station_aperture import prepare

        validate_listening_selection(
            req.model_id,
            req.listening_mode,
            req.audio_model,
            req.route_preset,
            explicit_passes=req.passes,
        )
        initial_policy = covenant_store.engine(override_name=req.covenant)

        def preflight(path):
            checker = covenant_store.engine(override_name=req.covenant)
            if (checker.covenant if checker else None) != (
                initial_policy.covenant if initial_policy else None
            ):
                raise HTTPException(423, "Covenant changed during aperture analysis")
            if req.aperture.views and req.aperture.retention.expires_at <= time.time():
                raise HTTPException(
                    423, "Spectral retention permission expired during analysis"
                )
            if req.aperture.views and (
                req.privacy_mode == "incognito"
                or background.config.incognito
                or req.ephemeral_delivery
                or req.raw_audio_policy == "not_stored"
            ):
                raise HTTPException(
                    423, "Private delivery forbids retained spectral views"
                )
            if req.source_admission is not None:
                try:
                    req.source_admission.check_policy(
                        req.source_type, "not_stored" if req.raw_audio_policy == "not_stored" else "temp"
                    )
                    req.source_admission.check_duration(measured_seconds(path))
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
            if checker:
                if checker.forbids_spectral_detail():
                    raise HTTPException(423, "Spectral detail withheld by active covenant")
                check_window(checker, measured_seconds(path))
                if (
                    checker.refuse_source(req.source_type)
                    or checker.refuse_quiet_hours()
                    or checker.refuse_missing_consent(consent_granted=req.consent_granted)
                ):
                    raise HTTPException(
                        423, "Aperture withheld by source or window covenant"
                    )
                if req.aperture.views and (
                    checker.forbids_retention("raw-audio")
                    or checker.forbids_retention("memory")
                ):
                    raise HTTPException(423, "Spectral retention withheld by covenant")

        with prepare(
            req, root=config.data_dir / "source-capture-temp", preflight=preflight
        ) as (bound, native):
            return gateway_listen_prepared(
                bound, file_window=file_window, native_analysis=native
            )

    def gateway_listen_prepared(
        req: GatewayListenRequest, *, file_window=None, native_analysis=None
    ) -> dict[str, object]:
        if req.source_type == "system_output" and (
            req.retain_library_audio or req.raw_audio_policy not in {None, "temp"}
        ):
            raise HTTPException(
                400, "System output permits temporary audio and record-only memory"
            )
        if req.ephemeral_delivery and (
            req.remember
            or req.privacy_mode != "incognito"
            or req.raw_audio_policy != "not_stored"
            or req.song_id
        ):
            raise HTTPException(
                400,
                "Ephemeral delivery requires incognito, no storage, no recognition and remember=false",
            )
        # Keep originals off the event, history, operation journal and broadcaster.
        originals = {} if req.remember and req.privacy_mode != "incognito" else None
        try:
            result = execute_listen_event(
                req, file_window=file_window, native_analysis=native_analysis, original_answers=originals
            )
        except HTTPException as exc:
            if exc.status_code != 423:
                raise
            checker = covenant_store.engine(override_name=req.covenant)
            if checker is None:
                raise
            source_type = _listening_source(req)
            detail = str(exc.detail)
            decision = decision_first_refusal(
                perception_path="oida_owned",
                source_type=source_type,
                refusal=detail.split(": ", 1)[-1],
                covenant_engine=checker,
                remember=req.remember and retain(req.privacy_mode, checker),
                gate="capture"
                if "bounded" in detail or "window" in detail
                else "input",
            )
            if retain(req.privacy_mode, checker):
                broadcaster.publish(
                    "listen_decided",
                    {
                        "route_outcome": decision["route_outcome"],
                        "source": source_type,
                    },
                )
            return {
                **decision,
                "background": background.status()
                if req.response_mode == "full"
                else {},
            }
        if result.get("outcome") == "refused":
            return result
        event = result["listening_event"]
        trace = None
        remembered: dict[str, Any] | None = None
        checker = covenant_store.engine(override_name=req.covenant)
        memory_retention_rule = checker and checker.forbids_retention("memory")
        if req.remember and memory_retention_rule:
            # Retention refused under the covenant: reported, never silent.
            event.setdefault("covenant", {}).setdefault("withheld", []).append(
                {"rule": "do_not_retain", "subject": "memory", "count": 1}
            )
        elif req.remember and retain(req.privacy_mode, checker):
            from oida.stage_timing import stage

            # History was published before the durable writes. Keep partial IDs out
            # of concurrent history snapshots until both stores have answered.
            event = {**event, "memory": dict(event.get("memory") or {})}
            result["listening_event"] = event
            with stage("remember"):
                remembered = remember_event(
                    event,
                    original_answers=originals,
                    native_analysis=native_analysis,
                    user_notes=req.user_notes,
                    human_listener_id=req.human_listener_id,
                    human_display_name=req.human_display_name,
                    tags=req.tags,
                    declared_lineage=req.declared_lineage,
                    declared_circuit=req.declared_circuit,
                )
            trace = remembered["trace"]
            background.record_memory_links(
                event["id"], trace_id=trace["id"],
                akousma_id=event["memory"].get("akousma_id"),
                human_akousma_id=event["memory"].get("human_akousma_id"),
            )
        if native_analysis is not None and req.aperture.views:
            saved_native = bool(remembered and remembered.get("akousma_id"))
            event["acoustics"]["retention_status"] = (
                "retained" if saved_native else "failed"
            )
            event["acoustics"]["views"] = [
                v
                if saved_native or v["state"] != "retained"
                else {**v, "state": "omitted", "reason": "Shared publication failed"}
                for v in native_analysis["bundle"]["views"]
            ]
        library_audio = None
        if native_analysis is not None and req.aperture.views:
            library_audio = dict(
                status="retained"
                if remembered and remembered.get("akousma_id")
                else "unavailable",
                record_id=remembered.get("akousma_id") if remembered else None,
                retention="governed-spectral-bundle",
                expires_at=req.aperture.retention.expires_at,
            )
        elif req.retain_library_audio:
            from oida.library_capture import retain_capture
            from oida.stage_timing import stage

            checker = covenant_store.engine(override_name=req.covenant)
            with stage("library_retain"):
                library_audio = retain_capture(
                    Path(req.path),
                    uploads_dir(),
                    record_id=remembered.get("akousma_id") if remembered else None,
                    event_id=str(event.get("id") or ""),
                    label=req.source_label or Path(req.path).name,
                    duration_seconds=(event.get("features") or {}).get("duration_s")
                    or req.capture_seconds,
                    source_type=req.source_type,
                    file_window=file_window,
                    parent_sound_id=req.library_parent_sound_id,
                    blocked=not retain(req.privacy_mode, checker)
                    or req.raw_audio_policy == "not_stored"
                    or req.ephemeral_delivery
                    or bool(
                        checker
                        and (
                            checker.forbids_retention("raw-audio")
                            or checker.forbids_retention("memory")
                        )
                    ),
                )
        retention_allowed = retain(event.get("privacy_mode"), checker) and not req.ephemeral_delivery
        if req.response_mode == "summary":
            from oida.listening_response import compact_listening_result

            return {
                **compact_listening_result(
                    event, remembered=remembered, remember_requested=req.remember,
                    retrievable=retention_allowed and bool(ctx.find_listening_event(event["id"])),
                ),
                "library_audio": library_audio,
                "retention_allowed": retention_allowed,
            }
        earworm = (
            trace.get("earworm")
            if isinstance(trace, dict)
            else earworm_context_for_event(event)
        )
        return {
            "contract": GATEWAY_CONTRACT,
            "perception_path": "oida_owned",
            "status": "complete",
            "outcome": "listened",
            "library_audio": library_audio,
            **result,
            "retention_allowed": retention_allowed,
            "earworm": earworm,
            "trace": trace,
            "akousma_id": remembered.get("akousma_id") if remembered else None,
            "human_akousma_id": remembered.get("human_akousma_id")
            if remembered
            else None,
            "shared_error": remembered.get("shared_error") if remembered else None,
            "human_error": remembered.get("human_error") if remembered else None,
        }

    @router.post("/remote/listen")
    def remote_listen_endpoint(
        file: UploadFile = File(...),
        direction: str = Form("past"),
        seconds: float = Form(30.0, gt=0, le=3600),
        route_preset_name: str = Form("basic"),
        lat: float | None = Form(None, ge=-90, le=90),
        lon: float | None = Form(None, ge=-180, le=180),
        accuracy_m: float | None = Form(None, ge=0),
        altitude_m: float | None = Form(None, ge=-12_000, le=100_000),
        location_label: str | None = Form(None),
        notes: str | None = Form(None),
        tags: str | None = Form(None),
        remember: bool = Form(True),
        device: str | None = Form(None),
        armed_at: str | None = Form(None),
        consent_granted: Literal["true", "false"] = Form("false"),
    ) -> dict[str, object]:
        """The remote ear: a phone records (past ring slice or future window),
        uploads the sound with its optional GPS fix, and gets the listening
        back. The server keeps the WAV, writes the akousma — the sound plus
        its listening file — into the shared store, and returns the results
        for the remote UI."""
        saved = save_admitted_upload(ctx, file, "live_input", consent_granted == "true")
        location: dict[str, Any] | None = None
        if lat is not None and lon is not None:
            location = {"lat": lat, "lon": lon, "source": "gps"}
            if accuracy_m is not None:
                location["accuracy_m"] = accuracy_m
            if altitude_m is not None:
                location["altitude_m"] = altitude_m
            if location_label:
                location["label"] = location_label
        tag_list = [tag.strip() for tag in (tags or "").split(",") if tag.strip()]
        request = GatewayListenRequest(
            path=str(saved["path"]),
            route_preset=route_preset_name,
            privacy_mode="session",
            source_type="live_input",
            source_label="oída remote ear",
            response_mode="full",
            consent_granted=consent_granted == "true",
            raw_audio_policy="external_ref",
            capture_direction=direction,
            capture_seconds=seconds,
            capture_trigger="remote-ear",
            location=location,
            # The remote route writes one richer, audio-retaining Akousma below.
            # Suppress the gateway's generic shared write so one request cannot
            # create two machine accounts for the same listening.
            remember=False,
            user_notes=notes,
            tags=["remote-ear", *tag_list],
        )
        try:
            result = gateway_listen_endpoint(request)
        except Exception:
            cleanup_failed_upload(Path(saved["raw_path"]))
            raise
        if result.get("outcome") != "listened" or not result.get("listening_event"):
            cleanup_failed_upload(Path(saved["raw_path"]))
            return {**result, "remote": {"direction": direction, "seconds": seconds}}
        event = (
            result["listening_event"]
            if isinstance(result.get("listening_event"), dict)
            else {}
        )
        remote_info: dict[str, object] = {
            "direction": direction,
            "seconds": seconds,
            "stored_path": str(saved["path"]),
        }
        retention_checker = covenant_store.engine()
        if retention_checker is not None and retention_checker.forbids_retention(
            "raw-audio"
        ):
            # The sound is heard and released: uploaded audio is removed and
            # the akousma (if any) will carry no uri — attributed, not silent.
            cleanup_failed_upload(Path(str(saved["raw_path"])))
            remote_info.pop("stored_path", None)
            remote_info["raw_audio_withheld"] = "do_not_retain:raw-audio"
        if retention_checker is not None and retention_checker.forbids_retention(
            "memory"
        ):
            remote_info["akousma_withheld"] = "do_not_retain:memory"
            if isinstance(event, dict):
                event.setdefault("covenant", {}).setdefault("withheld", []).append(
                    {"rule": "do_not_retain", "subject": "memory", "count": 1}
                )
            return {**result, "remote": remote_info}
        if not remember or not retain(event.get("privacy_mode"), retention_checker):
            return {**result, "remote": remote_info}

        trace = memory.remember(event, user_notes=None, tags=["remote-ear", *tag_list])
        event.setdefault("memory", {})["saved_trace_id"] = trace["id"]
        result["trace"] = trace
        result["earworm"] = trace.get("earworm")
        try:
            import akousma as _akousma

            from oida.akousma_bridge import (
                build_akousma_from_listen,
                build_human_response_akousma,
                persist_akousma,
            )

            store = _akousma.AkousmataStore()
            try:
                wav_path = Path(str(saved["path"]))
                uri: str | None = None
                if wav_path.exists():
                    uri = store.put_audio(
                        wav_path.read_bytes(), ext=wav_path.suffix.lstrip(".") or "wav"
                    )
                features = (
                    event.get("features")
                    if isinstance(event.get("features"), dict)
                    else {}
                )
                aggregate = (
                    event.get("aggregate")
                    if isinstance(event.get("aggregate"), dict)
                    else {}
                )
                audio: dict[str, Any] = {
                    "asset_id": f"remote_{event.get('id') or _akousma.new_id('cap')}",
                    "type": "capture",
                    "content_hash": f"sha256:{saved['sha256']}",
                }
                if uri:
                    audio["uri"] = uri
                if isinstance(features.get("duration_s"), (int, float)):
                    audio["duration_seconds"] = float(features["duration_s"])
                if isinstance(features.get("sample_rate"), (int, float)):
                    audio["sample_rate"] = int(features["sample_rate"])
                if isinstance(features.get("channels"), (int, float)):
                    audio["channels"] = int(features["channels"])
                perception_dict = (
                    result.get("perception_report")
                    if isinstance(result.get("perception_report"), dict)
                    else {}
                )
                command_output = (
                    result.get("command_output")
                    if isinstance(result.get("command_output"), dict)
                    else {}
                )
                listening: dict[str, Any] = {}
                signal = perception_dict.get("signal_interpretation")
                if isinstance(signal, dict) and signal:
                    listening["oida.signal"] = signal
                listening["oida.remote"] = {
                    "contract": event.get("contract") or "oida/listening-event/v0.3",
                    "summary": aggregate.get("short_summary") or aggregate.get("title"),
                    "aggregate": aggregate,
                    "claim_summary": local_claims(command_output.get("claim_summary")),
                    "route_preset": route_preset_name,
                    "event_id": event.get("id"),
                    "listening_context": event.get("listening_context") or {},
                    "listening_provenance": event.get("listening_provenance") or {},
                    "source_admission": (event.get("source") or {})
                    .get("details", {})
                    .get("source_admission"),
                    "pass_provenance": event.get("pass_provenance") or [],
                    "listening_passes": event.get("listening_passes") or [],
                    "route_decisions": event.get("route_decisions") or [],
                    "apparatus": event.get("apparatus") or {},
                    "disagreements": event.get("disagreements") or [],
                    "routes": event.get("routes") or [],
                    **(
                        {"audio_route": event["audio_route"]}
                        if isinstance(event.get("audio_route"), dict)
                        else {}
                    ),
                }
                # the covenant may have withheld or coarsened the location and
                # attached its identity — the record carries the event's truth
                event_location = (
                    event.get("location")
                    if isinstance(event.get("location"), dict)
                    else None
                )
                record = build_akousma_from_listen(
                    audio=audio,
                    listening=listening,
                    origin="live-input",
                    device=device or "phone microphone via oída remote ear",
                    tags=["remote-ear", *tag_list],
                    summary=str(
                        aggregate.get("short_summary") or aggregate.get("title") or ""
                    )
                    or None,
                    location=event_location,
                    capture={
                        "direction": direction,
                        "seconds": seconds,
                        "trigger": "remote-ear",
                        "armed_at": armed_at,
                    },
                    covenant=event.get("covenant"),
                    listening_identity=(
                        event.get("listening_identity")
                        if isinstance(event.get("listening_identity"), dict)
                        else None
                    ),
                    disagreements=(
                        event.get("disagreements")
                        if isinstance(event.get("disagreements"), list)
                        else None
                    ),
                    actions=[
                        {
                            "action_id": f"remote_store_{event.get('id') or 'listen'}",
                            "proposal": "Store this remote-ear listening in local Akousmata memory.",
                            "status": "executed",
                            "authority": {
                                "mode": "execute_scoped",
                                "scopes": ["memory.remember", "audio.store_local"],
                                "granted_by": "remote-ear request",
                                "expires_at": None,
                                "requires_confirmation": False,
                                "reversible": True,
                            },
                            "receipt": {
                                "created_at": str(event.get("created_at") or "unknown"),
                                "actor": "oida.remote-ear",
                                "result": "local akousma write requested",
                                "recovery": "akousmata delete/forget",
                            },
                        }
                    ],
                )
                akousma_id = persist_akousma(record, store=store)
                owner_journal.record_reference(
                    akousma_id, event_id=event.get("id"), record=record
                )
                remote_info["akousma_id"] = akousma_id
                result["akousma_id"] = akousma_id
                if uri:
                    remote_info["audio_uri"] = uri
                if isinstance(event, dict):
                    event.setdefault("memory", {})["akousma_id"] = akousma_id
                if isinstance(notes, str) and notes.strip():
                    try:
                        human_profile = human_account_profile()
                        human_record = build_human_response_akousma(
                            record,
                            akousma_id,
                            notes,
                            listener_id=human_profile["listener_id"],
                            display_name=human_profile["display_name"] or None,
                            privacy=human_profile["privacy"],
                        )
                        human_akousma_id = persist_akousma(human_record, store=store)
                        owner_journal.record_reference(
                            human_akousma_id,
                            event_id=event.get("id"),
                            record=human_record,
                        )
                        remote_info["human_akousma_id"] = human_akousma_id
                        result["human_akousma_id"] = human_akousma_id
                    except Exception as exc:
                        LOGGER.warning(
                            "remote listen: linked human Akousma write failed: %s", exc
                        )
                        result["human_error"] = "linked human Akousmata write failed"
            finally:
                store.close()
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 — the listen already succeeded; report the store miss honestly
            LOGGER.warning("remote listen: akousma write failed: %s", exc)
            remote_info["akousma_error"] = "shared Akousmata memory write failed"
            result["shared_error"] = "shared Akousmata memory write failed"
        return {**result, "remote": remote_info}

    @router.post("/gateway/harness")
    def gateway_harness_endpoint(req: GatewayHarnessRequest) -> dict[str, object]:
        schema_path = REPO_ROOT / "oida" / "schemas" / "host-perception.schema.json"
        try:
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            jsonschema.Draft202012Validator(schema).validate(req.perception)
            declared_context = (
                req.perception.get("listening_context")
                if isinstance(req.perception.get("listening_context"), dict)
                else None
            )
            if (
                declared_context
                and declared_context.get("contract") == "akouo/listening-context/v2"
            ):
                AkouoLoader().validate("listening-context", declared_context)
            result = harness_host_perception(
                req.perception,
                route_preset_id=req.route_preset,
                command=req.command,
                question=req.question,
                remember=req.remember and retain(req.privacy_mode),
                memory=memory,
                privacy_mode=_privacy_mode(req.privacy_mode),
                raw_audio_policy=_raw_audio_policy(req.raw_audio_policy),
                enabled_skill_ids=req.enabled_skill_ids,
                disabled_skill_ids=req.disabled_skill_ids,
                covenant_engine=covenant_store.engine(),
                listening_identity_snapshot=current_listening_identity_snapshot(),
            )
            listening_event = result.get("listening_event")
            result["retention_allowed"] = retain(req.privacy_mode) and isinstance(listening_event, dict)
            if not retain(req.privacy_mode):
                background.finish_action(None)
            elif isinstance(listening_event, dict):
                background.finish_action(listening_event)
                broadcaster.publish(
                    "host_listen_completed",
                    {
                        "listening_event": listening_event,
                        "host": req.perception.get("host"),
                        "route_preset": req.route_preset,
                    },
                )
            else:
                broadcaster.publish(
                    "host_listen_decided",
                    {
                        "route_outcome": result.get("route_outcome"),
                        "host": req.perception.get("host"),
                        "route_preset": req.route_preset,
                    },
                )
            return result
        except jsonschema.ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"host perception failed schema validation: {exc.message}",
            ) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=423, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/listen-event/rerun")
    def listen_event_rerun_endpoint(req: ListenEventRerunRequest) -> dict[str, object]:
        try:
            preset = route_preset(req.route_preset)
            source_event = dict(req.event or {})
            path = _rerun_path(source_event, req.path)
            source = source_event.get("source")
            source_type = _audio_source_type(
                str(source.get("type") or "file") if isinstance(source, dict) else "file"
            )
            covenant_engine, passes, covenant_rules_applied, recheck = prepare_covenant_perception(
                path,
                source_type=source_type,
                passes=preset.moss_passes,
                consent_granted=req.consent_granted,
            )
            path, segment, privacy_mode, raw_audio_policy = _rerun_segment(
                source_event,
                path_override=str(path),
                privacy_mode=req.privacy_mode,
                raw_audio_policy=req.raw_audio_policy,
            )
            covenant_withheld: list[dict[str, object]] = []
            validate_skills(req, preset.id)
            roles = report_roles(engine, passes)
            plan, modes = plan_for_report(req, preset)
            recheck()
            with engine.request_policy(
                source_type=source_type,
                stop_check=recheck,
                listening_modes=modes,
                privacy_mode=privacy_mode,
                covenant_engine=covenant_engine,
                allow_external_source=req.allow_external_audio,
                allow_external_speech=req.allow_external_speech,
                allow_external_text=req.allow_external_text,
                allow_external_memory=req.allow_external_memory,
                includes_memory=True,
                covenant_block=(
                    source_event.get("covenant")
                    if isinstance(source_event.get("covenant"), dict)
                    else None
                ),
            ) as audio_policy:
                perception = ctx.server.report(
                    engine,
                    str(path),
                    f"oida-route-rerun-{preset.id}",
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
                segment=segment,
                route_preset_id=preset.id,
                enabled_skill_ids=req.enabled_skill_ids,
                disabled_skill_ids=req.disabled_skill_ids,
                privacy_mode=privacy_mode,
                raw_audio_policy=raw_audio_policy,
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
            elif req.remember and retain(privacy_mode, covenant_engine):
                trace = memory.remember(
                    event, tags=["route-rerun", f"route-{preset.id}"]
                )
                event.setdefault("memory", {})["saved_trace_id"] = trace["id"]
            route_comparison = compare_route_events(
                source_event,
                event,
                signal_fields=req.comparison_signal_fields,
                min_abs_signal_delta=req.comparison_min_abs_signal_delta,
                changed_only=req.comparison_changed_only,
            )
            recheck()
            background.finish_action(event if retain(privacy_mode, covenant_engine) else None)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "route_rerun": {
                "from_event_id": source_event.get("id"),
                "route_preset": preset.id,
                "path": str(path),
                "raw_audio_policy": raw_audio_policy,
            },
            "route_comparison": route_comparison,
            "trace": trace,
            "listening_event": event,
            "perception_report": perception_dict,
            "command_output": command_output,
            "background": background.status(),
        }

    return router, {
        "audio_health": audio_health,
        "gateway_listen_endpoint": gateway_listen_endpoint,
        "execute_listen_event": execute_listen_event,
        "validate_listening_selection": validate_listening_selection,
    }
