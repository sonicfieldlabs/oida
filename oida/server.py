from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import os
import posixpath
import secrets
import sys
import threading
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote


try:
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import JSONResponse
    from fastapi.staticfiles import StaticFiles
    from pydantic import BaseModel, ConfigDict, Field, model_validator
except ModuleNotFoundError as exc:  # pragma: no cover - exercised only without deps
    FastAPI = None  # type: ignore[assignment]
    HTTPException = RuntimeError  # type: ignore[assignment]

    def Form(default=None, **_):  # type: ignore[no-redef]
        return default

    BaseModel = object  # type: ignore[assignment,misc]
    ConfigDict = dict  # type: ignore[assignment,misc]

    def Field(default=None, **_):  # type: ignore[no-redef]
        return default

    def model_validator(**_):  # type: ignore[no-redef]
        return lambda function: function

    FASTAPI_IMPORT_ERROR = exc
else:
    FASTAPI_IMPORT_ERROR = None

from oida.retention import may_retain
from oida.config import REPO_ROOT, load_config, uploads_dir
from oida.akouo_skills import route_preset
from oida.background import BackgroundRuntime
from oida.conversation import ConversationStore
from oida.contracts import (
    new_id,
)
from oida.covenant import CovenantStore
from oida.engine import build_engine
from oida.engine_base import EngineUnavailable
from oida.generation import GenerationStore
from oida.listening_identity import (
    ListeningIdentitySnapshot,
    ListeningIdentityStore,
)
from oida.live import LiveManager
from oida.memory import AkousmataStore
from oida.native_temp_audio import (
    finalize_native_temp_audio_session,
)
from oida.privacy import redact_event_audio_for_policy
from oida.raw_audio import (
    finalize_upload_audio_session,
)
from oida.reporting import (
    report as report,
    report_to_dict as report_to_dict,
)
from oida.reasoning.contracts import ModelDescriptor, ModelRole
from oida.reasoning.audio_router import RoutedAudioEngine
from oida.reasoning.budget import BudgetLedger
from oida.reasoning.model_catalog import find_model_spec
from oida.reasoning.oauth import OpenRouterOAuth
from oida.reasoning.orchestrator import ReasoningOrchestrator, TurnOptions
from oida.reasoning.registry import build_provider_registry
from oida.reasoning.secrets import (
    default_secret_store,
)
from oida.reasoning.settings import ReasoningSettingsStore
from oida.relisten import TargetedRelistener
from oida.sonicfield import SonicFieldBridge
from oida.songid import identify_song


from oida.routes import ServerContext
from oida.routes.helpers import (
    MAX_UPLOAD_BYTES as MAX_UPLOAD_BYTES,
    _LOOPBACK_HOSTNAMES as _LOOPBACK_HOSTNAMES,
    LOGGER as LOGGER,
    _CAPTURE_DIRECTIONS as _CAPTURE_DIRECTIONS,
    _UploadTooLargeError as _UploadTooLargeError,
    _chunk_overlap as _chunk_overlap,
    EventBroadcaster as EventBroadcaster,
    _hostname_only as _hostname_only,
    _reject_json_constant as _reject_json_constant,
    scan_moss_models as scan_moss_models,
    pass_limits as pass_limits,
    dispatch_deadline as dispatch_deadline,
    _capture_direction as _capture_direction,
    _capture_info as _capture_info,
    _validated_location as _validated_location,
    save_upload as save_upload,
    sample_tone_path as sample_tone_path,
    normalize_audio as normalize_audio,
    upload_processing_info as upload_processing_info,
    cleanup_failed_upload as cleanup_failed_upload,
    sanitize_filename as sanitize_filename,
    sha256_file as sha256_file,
    _require_existing_path as _require_existing_path,
    _rerun_segment as _rerun_segment,
    _source_descriptor_from_event as _source_descriptor_from_event,
    _segment_raw_audio_policy as _segment_raw_audio_policy,
    _event_route_ids as _event_route_ids,
    _stable_json_hash as _stable_json_hash,
    _privacy_mode as _privacy_mode,
    _raw_audio_policy as _raw_audio_policy,
    _audio_source_type as _audio_source_type,
)
from oida.routes.models import (
    OidaRequest as OidaRequest,
    PathRequest as PathRequest,
    TranscribeRequest as TranscribeRequest,
    CaptionRequest as CaptionRequest,
    QaRequest as QaRequest,
    ConversationAskRequest as ConversationAskRequest,
    ConversationCommitRequest as ConversationCommitRequest,
    ReasoningCredentialRequest as ReasoningCredentialRequest,
    GenerationPromptRequest as GenerationPromptRequest,
    GenerationRelistenRequest as GenerationRelistenRequest,
    ThinkRequest as ThinkRequest,
    ReportRequest as ReportRequest,
    ListenEventRequest as ListenEventRequest,
    AudioProbeRequest as AudioProbeRequest,
    GatewayListenRequest as GatewayListenRequest,
    GatewayWindowRequest as GatewayWindowRequest,
    GatewayHarnessRequest as GatewayHarnessRequest,
    GatewayRouteRequest as GatewayRouteRequest,
    ListenEventRerunRequest as ListenEventRerunRequest,
    MossAnalysisRequest as MossAnalysisRequest,
    AkouoHarnessRequest as AkouoHarnessRequest,
    LiveStartRequest as LiveStartRequest,
    LiveSessionRequest as LiveSessionRequest,
    LiveCaptureRequest as LiveCaptureRequest,
    CovenantSaveRequest as CovenantSaveRequest,
    CovenantActivateRequest as CovenantActivateRequest,
    ListeningIdentitySaveRequest as ListeningIdentitySaveRequest,
    MemoryRememberRequest as MemoryRememberRequest,
    MemoryForgetRequest as MemoryForgetRequest,
    HumanListeningRememberRequest as HumanListeningRememberRequest,
    MemorySimilarRequest as MemorySimilarRequest,
    BackgroundConfigRequest as BackgroundConfigRequest,
    BackgroundHistoryPinRequest as BackgroundHistoryPinRequest,
    BackgroundHistoryBatchPinRequest as BackgroundHistoryBatchPinRequest,
    BackgroundHistoryClearRequest as BackgroundHistoryClearRequest,
    BackgroundHistoryArchiveRequest as BackgroundHistoryArchiveRequest,
    BackgroundCaptureRequest as BackgroundCaptureRequest,
    NativeSystemAudioAnalyzeRequest as NativeSystemAudioAnalyzeRequest,
    NativeSystemAudioCleanupRequest as NativeSystemAudioCleanupRequest,
    RawAudioWipeRequest as RawAudioWipeRequest,
    SonicFieldExploreRequest as SonicFieldExploreRequest,
    CaptureRequestBody as CaptureRequestBody,
    CaptureRequestClaimBody as CaptureRequestClaimBody,
    SessionCreateRequest as SessionCreateRequest,
    SessionRenameRequest as SessionRenameRequest,
    EventRenameRequest as EventRenameRequest,
    EngineModelBody as EngineModelBody,
    SonicFieldRevealRequest as SonicFieldRevealRequest,
)


def _workspace_bound_read_path(path: str) -> bool:
    normalized = posixpath.normpath("/" + unquote(path).lstrip("/"))
    if normalized in {"/owner/changes", "/akousmata/auditum", "/library/api/auditum"}:
        return True
    if normalized.startswith(("/owner/changes/", "/akousmata/auditum/", "/library/api/auditum/")):
        return True
    return (
        normalized.startswith("/library/api/constellations/")
        and normalized.endswith("/auditum-collection")
    )


def _auditum_wire_limit(path: str, content_type: str) -> int | None:
    if path in {"/akousmata/auditum/export", "/owner/exchange/auditum-offer"}:
        return 256 * 1024
    if path not in {"/akousmata/auditum/import", "/library/api/auditum/import", "/owner/exchange/auditum-receive"}:
        return None
    from akousmata_app.auditum_io import MAX_AUDITUM_IMPORT_BYTES

    if path == "/owner/exchange/auditum-receive":
        return MAX_AUDITUM_IMPORT_BYTES * 4 // 3 + 16384
    if content_type.split(";", 1)[0].strip() in ("application/json", ""):
        return MAX_AUDITUM_IMPORT_BYTES * 4 // 3 + 4096
    return MAX_AUDITUM_IMPORT_BYTES


def create_app(
    profile: str | None = None, host: str | None = None, port: int | None = None
) -> Any:
    if FastAPI is None:
        raise RuntimeError(
            "FastAPI dependencies are not installed; run `uv sync` first"
        ) from FASTAPI_IMPORT_ERROR

    config = load_config(profile=profile, host=host, port=port)
    from oida.owner_journal import OwnerJournal

    owner_journal = OwnerJournal(config.data_dir / "owner-journal.sqlite3")
    evidence_setting = os.environ.get("OIDA_APPARATUS_EVIDENCE")
    evidence_manifest = (
        Path(evidence_setting).expanduser().resolve() if evidence_setting else None
    )
    local_engine = build_engine(config)
    covenant_store = CovenantStore(config.data_dir)
    memory = AkousmataStore(current_policy=covenant_store.engine)
    from oida.audio_decisions import AudioDecisionSettings

    audio_settings = AudioDecisionSettings(config.data_dir / "audio-decisions.json")
    listening_identity_store = ListeningIdentityStore(config.data_dir)
    background = BackgroundRuntime(current_policy=covenant_store.engine)
    live = LiveManager(retain_manifest=lambda: may_retain(
        "ephemeral", covenant_store.engine(), incognito=background.config.incognito
    ))
    from oida.local_passages import LocalPassages, install_denial_handler, local_passage_router
    local_passages = LocalPassages.from_environment()
    conversations = ConversationStore(config.data_dir / "sessions" / "conversations",
                                      local_passage_policy=local_passages.authorize_conversation)
    reasoning_settings = ReasoningSettingsStore(
        config.data_dir / "settings" / "reasoning.json"
    )
    reasoning_secrets = default_secret_store()
    reasoning_budget = BudgetLedger(config.trial_dir)
    engine = RoutedAudioEngine(
        local_engine,
        settings_store=reasoning_settings,
        secret_store=reasoning_secrets,
        covenant_store=covenant_store,
        listening_identity_store=listening_identity_store,
        incognito_getter=lambda: bool(background.config.incognito),
        budget_ledger=reasoning_budget,
    )
    generations = GenerationStore()
    broadcaster = EventBroadcaster()
    sonicfield = SonicFieldBridge(config.sonicfield_root)
    navigator_watcher: Any | None = None
    navigator_load_settings: Any | None = None
    navigator_ensure_human_profile: Any | None = None
    mcp_http_app: Any | None = None
    mcp_session_manager: Any | None = None
    try:
        from oida.mcp_server import create_http_gateway

        mcp_http_app, mcp_session_manager = create_http_gateway()
    except ImportError as exc:
        LOGGER.warning("MCP gateway is unavailable: %s", exc)
    try:
        uploads_dir().mkdir(parents=True, exist_ok=True)
    except OSError:
        LOGGER.warning("could not create audio dir %s", uploads_dir())

    engine_monitor: dict[str, Any] = {
        "state": "stub"
        if config.profile == "stub"
        else ("loopback" if config.profile == "cuda-server" else "cold"),
        "detail": "stub profile produces no model perception; DSP still listens"
        if config.profile == "stub"
        else None,
        "warmed_ms": None,
    }
    engine_monitor_lock = threading.RLock()
    perception_role_notes: list[str] = []
    weights_root = REPO_ROOT / "weights"
    available_models = scan_moss_models(weights_root, (config.instruct_model, config.thinking_model, config.backup_model))

    def current_listening_identity_snapshot() -> ListeningIdentitySnapshot:
        try:
            return listening_identity_store.snapshot()
        except (OSError, ValueError):
            # Identity is optional orientation. A malformed manual edit stays
            # repairable through /listening without disabling perception.
            return ListeningIdentitySnapshot.empty()

    def prepare_covenant_perception(
        path: str | Path,
        *,
        source_type: str,
        passes: list[str] | tuple[str, ...],
        consent_granted: bool = False,
    ) -> tuple[Any | None, list[str], list[str], Callable[[], bool]]:
        """Apply the active Covenant's input/content gates to a new hearing."""
        from oida.routes.perception_policy import check_input, check_window, dispatch_guard, measured_seconds
        checker = covenant_store.engine()
        check_input(checker, source_type, consent_granted)
        recheck = dispatch_guard(
            covenant_store, checker, Path(path), source_type, consent_granted
        )
        if checker is None:
            return None, list(passes), [], recheck
        if checker.max_window_seconds() is not None:
            check_window(checker, measured_seconds(path))
            recheck()
        selected, rules = checker.filter_passes(list(passes))
        return checker, selected, rules, recheck

    def resolve_moss_model(model_id: str) -> str | None:
        normalized = str(model_id or "").strip()
        if normalized == "instruct":
            return config.instruct_model
        if normalized == "thinking":
            return config.thinking_model
        spec = find_model_spec("oida_moss", normalized)
        # Installed deployments can keep checkpoints outside REPO_ROOT/weights.
        # Prefer an explicitly configured local target of this exact catalogue
        # identity; an unrelated configured model must not satisfy the request.
        if spec is not None and spec.integration_status != "configured_alias":
            for configured in (config.instruct_model, config.thinking_model):
                configured_spec = find_model_spec("oida_moss", configured)
                if (
                    configured_spec is not None
                    and configured_spec.id == spec.id
                    and (Path(configured) / "config.json").is_file()
                ):
                    return configured
        matches = [item for item in available_models if normalized in {str(item.get("name")), str(item.get("path")), str(item.get("selector"))}]
        if len(matches) > 1:
            raise HTTPException(400, "Ambiguous checkpoint name; select its exact local selector")
        selected = next(
            (
                item
                for item in available_models
                if str(item.get("name")) == normalized
                or str(item.get("path")) == normalized
                or str(item.get("selector")) == normalized
            ),
            None,
        )
        if selected:
            return str(selected["path"])
        if spec is not None:
            local = next(
                (
                    item
                    for item in available_models
                    if str(item.get("name", "")).lower()
                    in {
                        spec.id.rsplit("/", 1)[-1].lower(),
                        *(alias.lower() for alias in spec.aliases),
                    }
                ),
                None,
            )
            if local:
                return str(local["path"])
            if config.allow_hf_hub:
                return spec.id
        return None

    def moss_model_descriptors() -> list[ModelDescriptor]:
        runtime = engine.runtime_status()
        loaded_names = {
            Path(str(value)).name
            for value in runtime.get("loaded_models", [])
            if str(value).strip()
        }

        def configured_metadata(model_ref: str) -> dict[str, object]:
            path = Path(model_ref).expanduser()
            installed = path.is_dir() and (path / "config.json").exists()
            name = path.name
            return {
                "configured": True,
                "installed": installed,
                "available": installed or config.profile == "cuda-server",
                "loaded": name in loaded_names,
                **({"path": str(path)} if installed else {}),
            }

        aliases = [
            ModelDescriptor(
                id="instruct",
                provider_id="oida_moss",
                name=f"MOSS-Audio Instruct · {Path(config.instruct_model).name}",
                capabilities=["audio", "perception", "fast_perception"],
                locality="local",
                metadata={
                    "role": "fast_perception",
                    **configured_metadata(config.instruct_model),
                },
            ),
            ModelDescriptor(
                id="thinking",
                provider_id="oida_moss",
                name=f"MOSS-Audio Thinking · {Path(config.thinking_model).name}",
                capabilities=[
                    "audio",
                    "perception",
                    "deep_perception",
                    "targeted_relisten",
                ],
                locality="local",
                metadata={
                    "role": "deep_perception",
                    **configured_metadata(config.thinking_model),
                    **({"available": False, "role_ambiguity": "Configured Instruct and Thinking refer to the same checkpoint; deep role refused"} if runtime.get("role_ambiguity") else {}),
                },
            ),
        ]
        checkpoints = [
            ModelDescriptor(
                id=(
                    spec.id
                    if (spec := find_model_spec("oida_moss", str(item["name"])))
                    is not None
                    else str(item["name"])
                ) if sum(other["name"] == item["name"] for other in available_models) == 1 else str(item["selector"]),
                provider_id="oida_moss",
                name=(model_spec.name if (model_spec := find_model_spec("oida_moss", str(item["name"]))) is not None else str(item["name"])),
                capabilities=[
                    "audio",
                    "perception",
                    "deep_perception"
                    if item.get("kind_hint") == "thinking"
                    else "fast_perception",
                    *(
                        ["targeted_relisten"]
                        if item.get("kind_hint") == "thinking"
                        else []
                    ),
                ],
                locality="local",
                metadata={
                    "selector": item.get("selector"),
                    "size_gb": item.get("size_gb"),
                    "kind_hint": item.get("kind_hint"),
                    "description": item.get("description"),
                    "installed": True,
                    "available": True,
                    "loaded": str(item.get("name") or "") in loaded_names,
                    "path": str(item.get("path") or ""),
                },
            )
            for item in available_models
            if str(item.get("name")) not in {"instruct", "thinking"}
        ]
        return [*aliases, *checkpoints]

    def reasoning_registry(settings=None):
        selected_settings = settings or reasoning_settings.load()
        registry = build_provider_registry(
            selected_settings,
            secret_store=reasoning_secrets,
            moss_models=moss_model_descriptors(),
            moss_available=(
                config.profile == "cuda-server"
                or (config.profile != "stub" and bool(available_models))
            ),
        )
        registry.trial_budget = reasoning_budget
        return registry

    reasoning = ReasoningOrchestrator(
        settings_store=reasoning_settings,
        secret_store=reasoning_secrets,
        conversations=conversations,
        memory=memory,
        listening_identity_store=listening_identity_store,
        relistener=TargetedRelistener(
            engine,
            covenant_store,
            model_resolver=resolve_moss_model,
        ),
        registry_factory=reasoning_registry,
        local_passages=local_passages,
    )
    openrouter_oauth = OpenRouterOAuth(reasoning_secrets)

    def engine_status() -> dict[str, Any]:
        runtime = engine.runtime_status()
        with engine_monitor_lock:
            if config.profile == "mac-mps":
                if runtime.get("loaded_models"):
                    engine_monitor["state"] = "ready"
                elif engine_monitor["state"] == "ready":
                    # A previous warm-up timestamp is not proof of residency.
                    # Model switching or a failed load can leave the runtime
                    # empty; expose that as cold so launch recovery runs again.
                    engine_monitor["state"] = "cold"
            assignments = runtime.get("assignments") or {}
            return {
                "profile": config.profile,
                "state": engine_monitor["state"],
                "detail": engine_monitor["detail"],
                "warmed_ms": engine_monitor["warmed_ms"],
                "loaded_models": runtime.get("loaded_models", []),
                "device": runtime.get("device"),
                "prewarm": config.prewarm,
                "chunk_seconds": config.moss_chunk_seconds,
                "instruct_model": assignments.get("instruct")
                or (
                    Path(config.instruct_model).name if config.instruct_model else None
                ),
                "thinking_model": assignments.get("thinking")
                or (
                    Path(config.thinking_model).name if config.thinking_model else None
                ),
                "available_models": available_models,
                "role_application_notes": list(perception_role_notes),
                "native_decoder": runtime.get("native_decoder"),
                "role_ambiguity": runtime.get("role_ambiguity", False),
            }

    def enrich_music_id(
        event: dict[str, Any],
        path: Path,
        *,
        preset_id: str,
        requested: bool,
        withheld_reason: str | None = None,
    ) -> None:
        """Attach an opt-in ShazamIO result directly to a listening event.

        Missing dependencies, network errors, and no-match responses stay as
        visible metadata and never suppress the descriptive listening result.
        """
        if not requested or preset_id != "music":
            return
        if withheld_reason:
            event["music_id"] = {
                "provider": "withheld",
                "matched": False,
                "note": withheld_reason,
            }
            return
        result = identify_song(path, enabled=True)
        event["music_id"] = result
        if result.get("matched"):
            tags = event.setdefault("tags", [])
            if isinstance(tags, list) and "music-id" not in tags:
                tags.append("music-id")

    def _prewarm_engine(model_kind: str = "instruct") -> None:
        with engine_monitor_lock:
            engine_monitor["state"] = "warming"
            engine_monitor["detail"] = None
        broadcaster.publish("engine", engine_status())
        started = time.perf_counter()
        try:
            engine.prewarm(model_kind)
            with engine_monitor_lock:
                engine_monitor["state"] = "ready"
                engine_monitor["warmed_ms"] = round(
                    (time.perf_counter() - started) * 1000
                )
        except Exception as exc:
            with engine_monitor_lock:
                engine_monitor["state"] = "degraded"
                engine_monitor["detail"] = str(exc)
        broadcaster.publish("engine", engine_status())

    def start_prewarm(model_kind: str = "instruct") -> bool:
        with engine_monitor_lock:
            if config.profile != "mac-mps" or engine_monitor["state"] == "warming":
                return False
            # Claim the warming state atomically: sync FastAPI handlers may run
            # on different worker threads.
            engine_monitor["state"] = "warming"
        threading.Thread(
            target=_prewarm_engine,
            args=(model_kind,),
            name="oida-moss-prewarm",
            daemon=True,
        ).start()
        return True

    source_shutdown_callbacks = []
    from oida.operation_control import Operations

    operations = Operations(owner_journal)
    source_shutdown_callbacks.append(operations.close)

    @asynccontextmanager
    async def lifespan(_app: Any):
        # Initialize before lifecycle consumers or incoming requests can race in
        # the canonical store's legacy check-then-ALTER migrations. Construction
        # alone stays lazy, including clients that only inspect a source preview.
        from akousma import AkousmataStore as CanonicalAkousmataStore
        from akousma import default_store_path as canonical_memory_root

        with CanonicalAkousmataStore(canonical_memory_root()):
            pass
        async with AsyncExitStack() as stack:
            if mcp_session_manager is not None:
                await stack.enter_async_context(mcp_session_manager.run())
            broadcaster.bind_loop(asyncio.get_running_loop())
            if os.environ.get("OIDA_DAW_ENABLE") == "1":
                from oida.daw_socket import serve

                stack.enter_context(serve(_app.state.daw_owner))
            if navigator_watcher is not None and navigator_load_settings is not None:
                try:
                    navigator_settings = navigator_load_settings().get("watcher") or {}
                    if os.getenv(
                        "AKOUSMATA_WATCHER", "1"
                    ) != "0" and navigator_settings.get("enabled", True):
                        navigator_watcher.start(
                            ingest_seconds=float(
                                navigator_settings.get("ingest_seconds", 60)
                            ),
                            lint_minutes=float(
                                navigator_settings.get("lint_minutes", 30)
                            ),
                        )
                except Exception as exc:
                    LOGGER.warning("akousmata watcher startup failed: %s", exc)
            reasoning_workspace.start()
            try:
                yield
            finally:
                for stop_sources in source_shutdown_callbacks:
                    stop_sources()
                if navigator_watcher is not None:
                    try:
                        navigator_watcher.stop()
                    except Exception as exc:
                        LOGGER.warning("akousmata watcher shutdown failed: %s", exc)
                # Honor the default delete_after_session native-temp retention policy on shutdown.
                try:
                    finalize_native_temp_audio_session(
                        background.config.native_temp_audio_retention
                    )
                except Exception as exc:
                    LOGGER.warning("native temp-audio shutdown cleanup failed: %s", exc)
                try:
                    finalize_upload_audio_session(
                        background.config.upload_audio_retention
                    )
                except Exception as exc:
                    LOGGER.warning("upload-audio shutdown cleanup failed: %s", exc)

    from oida import __version__

    error_response = {
        "description": "The request could not be completed.",
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {"detail": {}},
                    "required": ["detail"],
                }
            },
        },
    }
    html_error_response = {
        400: {
            "description": "The browser authorization callback failed.",
            "content": {"text/html": {"schema": {"type": "string"}}},
        }
    }
    event_stream_response = {
        200: {
            "description": "A server-sent event stream.",
            "content": {
                "text/event-stream": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "event": {"type": "string"},
                            "data": {"type": "string"},
                        },
                        "required": ["data"],
                    }
                }
            },
        }
    }
    documented_error_codes = (400, 401, 403, 404, 409, 413, 422, 423, 500, 501, 503)
    app = FastAPI(
        title="oida",
        version=__version__,
        lifespan=lifespan,
        responses={
            code: copy.deepcopy(error_response) for code in documented_error_codes
        },
    )
    install_denial_handler(app)

    from oida.workspace_compat import (
        WORKSPACE_HEADER_NAMES,
        has_workspace_binding_headers,
        workspace_binding_headers,
        workspace_generation as resolve_workspace_generation,
        workspace_id as resolve_workspace_id,
    )

    workspace_id = resolve_workspace_id()
    workspace_generation = resolve_workspace_generation()
    workspace_binding = hashlib.sha256(
        json.dumps(
            [
                "oida",
                workspace_id,
                workspace_generation,
                str(config.data_dir.resolve()),
                str(config.audio_dir.resolve()),
                str(config.trial_dir.resolve()),
                str(Path(os.getenv("AKOUSMATA_PATH", "")).expanduser().resolve()),
            ],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()

    @app.middleware("http")
    async def _workspace_admission(request: Request, call_next: Any) -> Any:
        request.scope.pop("oida_workspace_verified", None)
        if (
            workspace_id
            and workspace_generation
            and (
                _workspace_bound_read_path(request.url.path)
                or request.method.upper() not in {"GET", "HEAD", "OPTIONS"}
                or has_workspace_binding_headers(request.headers)
            )
        ):
            try:
                supplied = workspace_binding_headers(request.headers)
            except ValueError:
                supplied = None
            expected = (workspace_id, workspace_generation, workspace_binding)
            if supplied != expected:
                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": "oida refused a stale or mismatched workspace binding"
                    },
                )
            request.scope["oida_workspace_verified"] = True
        # The mounted navigator has its own request and store checks, but
        # it cannot see this Oída instance's incognito state or covenant.
        if (
            request.method == "POST"
            and posixpath.normpath("/" + unquote(request.url.path).lstrip("/"))
            == "/library/api/auditum/import"
        ):
            from .auditum_retention import AuditumCandidate

            content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
            candidate = AuditumCandidate(
                await request.body(), json_envelope=content_type in {"", "application/json"},
            )
            try:
                source_preflight("file", None, None, True, auditum_candidate=candidate)
            except HTTPException as exc:
                return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
            except (KeyError, ValueError, TypeError):
                return JSONResponse(status_code=400, content={"detail": "Invalid Auditum upload"})
        # Multipart uploads may spool to disk before a route gets control.
        # Reject unscreened capture and direct model paths at admission.
        if request.method == "POST" and request.url.path.rstrip("/") in {
            "/upload", "/remote/listen", "/live/start", "/live/ingest", "/live/capture",
            "/transcribe", "/speech", "/caption", "/music", "/events", "/bioacoustics",
            "/moss-analysis", "/native/system-audio/analyze", "/akouo/listen",
            "/gateway/harness", "/listen-event/rerun", "/report", "/qa", "/think",
            "/generation/relisten", "/background/capture", "/background/capture-request",
            "/inputs/start", "/inputs/system-output/start",
        }:
            checker = covenant_store.engine()
            if checker and checker.speech_privacy_rule():
                return JSONResponse(status_code=423, content={
                    "detail": "Active speech screening requires the local listening gateway"
                })
        return await call_next(request)

    @app.get("/owner/identity")
    def owner_identity() -> dict[str, object]:
        return {
            "contract": "centaur/owner-identity/v1",
            "owner": "oida",
            "mode": "workspace" if workspace_id and workspace_generation else "legacy",
            "workspace_id": workspace_id,
            "generation": workspace_generation,
            "binding": workspace_binding,
            "pid": os.getpid(),
        }

    @app.exception_handler(EngineUnavailable)
    async def engine_unavailable_handler(
        _request: Request, exc: EngineUnavailable
    ) -> JSONResponse:
        LOGGER.warning("audio engine unavailable: %s", exc)
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    static_dir = Path(__file__).resolve().parent / "static"
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
    if mcp_http_app is not None:
        app.mount("/mcp", mcp_http_app, name="oida-mcp")

    # The complete Akousmata navigator is part of the Oída distribution. It is
    # mounted rather than forked, so standalone and embedded use share one app,
    # one store, and one watcher implementation.
    try:
        from akousmata_app import server as _navigator_server
        from akousmata_app import watcher as _navigator_watcher
        from akousmata_app.server import app as navigator_app
        from akousmata_app.settings import (
            ensure_human_profile as _navigator_ensure_human_profile,
        )
        from akousmata_app.settings import load as _navigator_load_settings

        navigator_watcher = _navigator_watcher
        navigator_load_settings = _navigator_load_settings
        navigator_ensure_human_profile = _navigator_ensure_human_profile

        _WORKSPACE_HEADER_BYTES = frozenset(name.encode("latin-1") for name in WORKSPACE_HEADER_NAMES)

        async def _mounted_navigator(scope: dict[str, Any], receive: Any, send: Any) -> None:
            if (
                scope.get("type") == "http"
                and scope.get("oida_workspace_verified") is True
                and workspace_id
                and workspace_generation
                and getattr(_navigator_server, "_WORKSPACE_ID", None) == workspace_id
                and getattr(_navigator_server, "_WORKSPACE_GENERATION", None) == workspace_generation
                and isinstance(getattr(_navigator_server, "_WORKSPACE_BINDING", None), str)
            ):
                filtered = [
                    (k, v)
                    for k, v in scope.get("headers", ())
                    if k.lower() not in _WORKSPACE_HEADER_BYTES
                ]
                filtered.extend([
                    (b"x-khipu-workspace", workspace_id.encode("latin-1")),
                    (b"x-khipu-generation", workspace_generation.encode("latin-1")),
                    (b"x-khipu-binding", _navigator_server._WORKSPACE_BINDING.encode("latin-1")),
                ])
                scope = {**scope, "headers": filtered}
            await navigator_app(scope, receive, send)

        app.mount("/library", _mounted_navigator, name="akousmata-navigator")
    except ImportError as exc:
        LOGGER.warning("akousmata navigator is unavailable: %s", exc)

    # oída→germ bridge (three buttons) over the shared akousma store; optional.
    try:
        from .akousma_bridge import build_germ_router

        app.include_router(build_germ_router())
    except ImportError:
        pass  # akousma package not installed; oída still boots without the bridge

    def human_account_profile(
        listener_id: str | None = None,
        display_name: str | None = None,
    ) -> dict[str, str]:
        """Resolve Oída's human account against the embedded library profile.

        The default path uses Akousmata's stable, private local ownership id so
        an account created in Oída is editable in the mounted library. Explicit
        request or environment overrides remain possible for external clients.
        """
        profile: dict[str, str] = {}
        if navigator_ensure_human_profile is not None:
            try:
                profile = dict(navigator_ensure_human_profile())
            except (OSError, ValueError, TypeError) as exc:
                LOGGER.warning("could not resolve the Akousmata human profile: %s", exc)
        env_listener = str(os.getenv("OIDA_HUMAN_LISTENER_ID") or "").strip()
        env_display = str(os.getenv("OIDA_HUMAN_DISPLAY_NAME") or "").strip()
        requested_listener = str(listener_id or "").strip()
        requested_display = str(display_name or "").strip()
        resolved_listener = (
            requested_listener
            or env_listener
            or str(profile.get("listener_id") or "").strip()
            or "oida-local-human"
        )
        has_display_override = bool(requested_display or env_display)
        resolved_display = (
            requested_display
            or env_display
            or str(profile.get("display_name") or "").strip()
        )
        uses_local_profile = (
            not requested_listener
            and not env_listener
            and resolved_listener == str(profile.get("listener_id") or "").strip()
        )
        privacy = (
            str(profile.get("privacy") or "private")
            if uses_local_profile and not has_display_override
            else "shared"
            if has_display_override
            else "private"
        )
        return {
            "listener_id": resolved_listener,
            "display_name": resolved_display,
            "privacy": privacy if privacy in {"private", "shared"} else "private",
        }

    wildcard_bind = str(config.host) in {"0.0.0.0", "::", ""}
    if str(config.host).strip("[]").lower() not in {"127.0.0.1", "::1", "localhost"} and not config.auth_token:
        raise RuntimeError(
            "Refusing to bind oida on a non-loopback or wildcard host without OIDA_AUTH_TOKEN (or legacy HMM_/AEAR_AUTH_TOKEN). "
            "Use 127.0.0.1 for tokenless local operation."
        )
    if wildcard_bind:
        LOGGER.warning(
            "oida is bound to %s; bearer-token auth is required and loopback Host protection is relaxed.",
            config.host,
        )
    allowed_hostnames = set(_LOOPBACK_HOSTNAMES)
    if config.host:
        allowed_hostnames.add(str(config.host).strip().lower())
    allowed_hostnames.update(config.trusted_hosts)

    @app.middleware("http")
    async def _strict_json_numbers(request: Request, call_next: Any) -> Any:
        content_type = str(request.headers.get("content-type") or "").lower()
        if request.url.path.rstrip("/") == "/agent-listening/listen":
            size = request.headers.get("content-length") or ""
            if not size.isascii() or not size.isdigit() or len(size) > 8 or int(size) > 16_032_768:
                return JSONResponse(status_code=413, content={"detail": "Expected a bounded listening packet"})
        limit = _auditum_wire_limit(request.url.path.rstrip("/"), content_type)
        if limit is not None:
            # Bound both declared and chunked input before Starlette or the JSON
            # number checker buffers it. Replay the bounded body via Request's cache.
            too_large = JSONResponse(status_code=413, content={"detail": "Auditum payload exceeds size limit"})
            size = request.headers.get("content-length")
            if size is not None and (
                not size.isascii() or not size.isdigit() or len(size) > 10 or int(size) > limit
            ):
                return too_large
            bounded = bytearray()
            async for chunk in request.stream():
                if len(chunk) > limit - len(bounded):
                    return too_large
                bounded.extend(chunk)
            request._body = bytes(bounded)
            del bounded
        if "json" in content_type:
            body = await request.body()
            # Python's JSON decoder accepts NaN/Infinity by default, while the
            # response encoder correctly refuses them. Reject only suspected
            # payloads here; valid JSON strings containing those words still
            # pass the strict parse.
            if body and (b"NaN" in body or b"Infinity" in body):
                try:
                    json.loads(body, parse_constant=_reject_json_constant)
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    return JSONResponse(
                        status_code=400,
                        content={"detail": "JSON numbers must be finite"},
                    )
        return await call_next(request)

    @app.middleware("http")
    async def _loopback_guard(request: Request, call_next: Any) -> Any:
        if config.auth_token:
            auth_header = request.headers.get("authorization", "")
            scheme, _, token = auth_header.partition(" ")
            # Compare as bytes: str compare_digest raises TypeError on non-ASCII
            # input, which would turn a malformed header into a 500 instead of 401.
            if scheme.lower() != "bearer" or not secrets.compare_digest(
                token.encode("utf-8", "surrogateescape"),
                config.auth_token.encode("utf-8", "surrogateescape"),
            ):
                return JSONResponse(
                    status_code=401, content={"detail": "valid bearer token required"}
                )
        # In localhost mode, refuse non-loopback Host headers (DNS-rebinding) and
        # cross-origin browser requests (CSRF). Wildcard/LAN mode is allowed only
        # when bearer-token auth is configured above.
        if not wildcard_bind:
            host_header = request.headers.get("host", "")
            if host_header and _hostname_only(host_header) not in allowed_hostnames:
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": "oida is local-first; requests with a non-loopback Host header are refused."
                    },
                )
            origin = request.headers.get("origin")
            if origin and (
                origin == "null" or _hostname_only(origin) not in allowed_hostnames
            ):
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": "cross-origin requests are refused; the oida daemon serves only its own dashboard."
                    },
                )
        return await call_next(request)

    def require_local_admin(request: Request) -> None:
        host = _hostname_only(request.headers.get("host", ""))
        client_host = str(request.client.host if request.client else "").lower()
        if host not in _LOOPBACK_HOSTNAMES or client_host not in {
            *_LOOPBACK_HOSTNAMES,
            "testclient",
        }:
            raise HTTPException(
                status_code=403,
                detail="reasoning settings, credentials, and OAuth may only be changed from this computer",
            )

    app.include_router(local_passage_router(local_passages, require_local_admin))

    def remember_event(
        event: dict[str, Any],
        *,
        tags: list[str] | None = None,
        native_analysis=None,
        original_answers=None,
        user_notes: str | None = None,
        human_listener_id: str | None = None,
        human_display_name: str | None = None,
        declared_lineage: dict[str, Any] | None = None,
        declared_circuit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write one result through Oida's compatibility trace and the shared
        Akousmata store. The UI calls both simply "Memory"; callers still get
        the legacy trace id while newer surfaces can navigate the shared record.
        """
        if not may_retain(event.get("privacy_mode"), covenant_store.engine(),
                          incognito=background.config.incognito):
            raise HTTPException(423, "Memory withheld by current policy")
        if event.get("specialist_evidence"):
            from oida.specialists.observations import disclose
            checker = covenant_store.engine()
            if checker and checker.forbids_retention("memory"):
                raise HTTPException(423, "Specialist memory withheld by current covenant")
            event["specialist_evidence"] = disclose(event, covenant_store.engine)["specialist_evidence"]
        memory_block = (
            event.get("memory") if isinstance(event.get("memory"), dict) else {}
        )
        event["memory"] = memory_block
        trace = memory.remember(event, user_notes=user_notes, tags=tags, original_answers=original_answers)
        memory_block["saved_trace_id"] = trace["id"]
        akousma_id: str | None = None
        human_akousma_id: str | None = None
        shared_error: str | None = None
        human_error: str | None = None
        try:
            segment = (
                event.get("segment") if isinstance(event.get("segment"), dict) else {}
            )
            data_ref = (
                segment.get("data_ref")
                if isinstance(segment.get("data_ref"), dict)
                else {}
            )
            source = (
                event.get("source") if isinstance(event.get("source"), dict) else {}
            )
            aggregate = (
                event.get("aggregate")
                if isinstance(event.get("aggregate"), dict)
                else {}
            )
            session = (
                event.get("session") if isinstance(event.get("session"), dict) else {}
            )
            audio: dict[str, Any] = {
                "asset_id": str(
                    segment.get("id") or event.get("id") or new_id("asset")
                ),
                "type": "capture",
            }
            sha256 = data_ref.get("sha256")
            if sha256:
                audio["content_hash"] = f"sha256:{sha256}"
            if isinstance(segment.get("duration_ms"), (int, float)):
                audio["duration_seconds"] = float(segment["duration_ms"]) / 1000
            if isinstance(segment.get("sample_rate"), (int, float)):
                audio["sample_rate"] = int(segment["sample_rate"])
            if isinstance(segment.get("channels"), (int, float)):
                audio["channels"] = int(segment["channels"])
            # Shared memory keeps derived listening by default. A durable or
            # externally referenced path may travel with it; temporary capture
            # paths are deliberately not promoted into durable memory.
            uri = str(data_ref.get("uri") or "")
            if uri and event.get("raw_audio_policy") in {"saved", "external_ref"}:
                audio["uri"] = uri if "://" in uri else f"file://{uri}"

            routes = (
                event.get("routes") if isinstance(event.get("routes"), list) else []
            )
            event_tags = (
                event.get("tags") if isinstance(event.get("tags"), list) else []
            )
            listening: dict[str, Any] = {
                "oida.listen": {
                    "contract": event.get("contract") or "oida/listening-event/v0.3",
                    "summary": aggregate.get("short_summary") or aggregate.get("title"),
                    "title": aggregate.get("title"),
                    "event_id": event.get("id"),
                    "features": event.get("features") or {},
                    "listening_context": event.get("listening_context") or {},
                    "listening_provenance": event.get("listening_provenance") or {},
                    "source_admission": (event.get("source") or {})
                    .get("details", {})
                    .get("source_admission"),
                    "file_window": (segment.get("metadata") or {}).get("file_window"),
                    "live_window": (segment.get("metadata") or {}).get("live_window"),
                    "pass_provenance": event.get("pass_provenance") or [],
                    "specialist_evidence": event.get("specialist_evidence") or [],
                    "listening_task_status": event.get("listening_task_status") or [],
                    "listening_passes": event.get("listening_passes") or [],
                    "route_decisions": event.get("route_decisions") or [],
                    "apparatus": event.get("apparatus") or {},
                    "disagreements": event.get("disagreements") or [],
                    "routes": [
                        {
                            "route_id": route.get("route_id"),
                            "summary": route.get("summary"),
                        }
                        for route in routes
                        if isinstance(route, dict)
                    ],
                    # The audio decision that chose the route, where one was asked for.
                    **(
                        {"audio_route": event["audio_route"]}
                        if isinstance(event.get("audio_route"), dict)
                        else {}
                    ),
                }
            }
            for lane in event.get("specialist_evidence") or []:
                if lane.get("status") == "complete":
                    listening["oida.specialist." + lane["task"]] = {
                        "summary": lane["model"]
                        + ": "
                        + lane["evidence"]["result"]["status"],
                        "specialist_evidence": lane["evidence"],
                        "analysis_frame": lane["frame"],
                        "source_sha256": lane["source_sha256"],
                    }
            for index, route in enumerate(routes):
                if not isinstance(route, dict):
                    continue
                structured = route.get("structured")
                if not isinstance(structured, dict):
                    continue
                route_id = str(route.get("route_id") or f"route-{index + 1}")
                namespace = f"akouo.{route_id}"
                if namespace in listening:
                    namespace = f"{namespace}.{index + 1}"
                listening[namespace] = {
                    "route_id": route_id,
                    "route_name": route.get("route_name"),
                    "summary": route.get("summary"),
                    **structured,
                }
            from .akousma_bridge import (
                build_akousma_from_listen,
                build_human_response_akousma,
                persist_akousma,
            )

            origin = {
                "live_input": "live-input",
                "buffer": "live-input",
                "system_output": "system-output",
                "external_stream": "system-output",
                "generated": "generated",
            }.get(str(source.get("type") or ""), "file")
            record = build_akousma_from_listen(
                audio=audio,
                listening=listening,
                origin=origin,
                lineage=declared_lineage,
                circuit=declared_circuit,
                device=str(source.get("label") or "") or None,
                session_id=str(session.get("id") or "") or None,
                tags=[
                    *(str(tag) for tag in event_tags if tag),
                    *(str(tag) for tag in (tags or []) if tag),
                ],
                summary=str(
                    aggregate.get("short_summary") or aggregate.get("title") or ""
                )
                or None,
                location=event.get("location")
                if isinstance(event.get("location"), dict)
                else None,
                capture=event.get("capture")
                if isinstance(event.get("capture"), dict)
                else None,
                covenant=event.get("covenant")
                if isinstance(event.get("covenant"), dict)
                else None,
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
                        "action_id": f"remember_{trace['id']}",
                        "proposal": "Remember this listening in the local Akousmata store.",
                        "status": "executed",
                        "authority": {
                            "mode": "execute_scoped",
                            "scopes": ["memory.remember"],
                            "granted_by": "explicit remember request",
                            "expires_at": None,
                            "requires_confirmation": False,
                            "reversible": True,
                        },
                        "receipt": {
                            "created_at": str(trace.get("createdAt") or "unknown"),
                            "actor": "oida",
                            "result": str(trace["id"]),
                            "recovery": "memory.forget",
                        },
                    }
                ],
            )
            if native_analysis is not None:
                from oida.station_aperture import persist as persist_native

                akousma_id = persist_native(record, native_analysis)
            else:
                akousma_id = persist_akousma(record)
            owner_journal.record_reference(
                akousma_id, event_id=event.get("id"), record=record
            )
            memory_block["akousma_id"] = akousma_id
            if isinstance(user_notes, str) and user_notes.strip():
                try:
                    human_profile = human_account_profile(
                        human_listener_id,
                        human_display_name,
                    )
                    human_record = build_human_response_akousma(
                        record,
                        akousma_id,
                        user_notes,
                        listener_id=human_profile["listener_id"],
                        display_name=human_profile["display_name"] or None,
                        privacy=human_profile["privacy"],
                    )
                    human_akousma_id = persist_akousma(human_record)
                    owner_journal.record_reference(
                        human_akousma_id, event_id=event.get("id"), record=human_record
                    )
                    memory_block["human_akousma_id"] = human_akousma_id
                except Exception as exc:
                    human_error = "linked human Akousmata write failed"
                    LOGGER.warning("linked human Akousmata write failed: %s", exc)
        except Exception as exc:
            # Compatibility memory is already durable at this point. A missing
            # or malformed optional shared-Akousmata installation must not turn
            # Remember into a failed request or lose the local trace.
            shared_error = "shared Akousmata memory write failed"
            LOGGER.warning("shared Akousmata memory write failed: %s", exc)
        return {
            "trace": trace,
            "event": event,
            "akousma_id": akousma_id,
            "human_akousma_id": human_akousma_id,
            "shared_error": shared_error,
            "human_error": human_error,
        }

    def find_listening_event(event_id: str, *, include_conversations: bool = True) -> dict[str, Any] | None:
        normalized = str(event_id or "").strip()
        if not normalized:
            return None
        candidates: list[Any] = [
            background.state.latest_event,
            *background.state.pinned_events,
            *background.state.recent_events,
        ]
        active = background.state.active_session
        if isinstance(active, dict):
            candidates.extend(active.get("events") or [])
        for archived in background.state.archived_sessions:
            if isinstance(archived, dict):
                candidates.extend(archived.get("events") or [])
        for candidate in candidates:
            if (
                isinstance(candidate, dict)
                and str(candidate.get("id") or "") == normalized
            ):
                return dict(candidate)
        if not include_conversations:
            return None  # A host conversation may contain client-supplied evidence.
        summaries = conversations.list(event_id=normalized, limit=1)
        if summaries:
            try:
                stored = conversations.get(str(summaries[0]["id"]))
            except (FileNotFoundError, ValueError):
                return None
            event = stored.get("event")
            return dict(event) if isinstance(event, dict) else None
        return None

    def apply_current_conversation_covenant(event: dict[str, Any]) -> dict[str, Any]:
        active = covenant_store.active()
        if active is None:
            return event
        governed = copy.deepcopy(event)
        historical = (
            governed.get("covenant")
            if isinstance(governed.get("covenant"), dict)
            else {}
        )
        block = active.reference()
        applied = {
            str(value)
            for value in historical.get("rules_applied", [])
            if isinstance(value, str)
        }
        withheld = [
            dict(value)
            for value in historical.get("withheld", [])
            if isinstance(value, dict)
        ]
        for rule in active.rules:
            verb = str(rule.get("verb") or "")
            subjects = [str(value) for value in rule.get("subjects") or []]
            if verb not in {"do_not_reveal", "do_not_retain", "ignore", "coarsen"}:
                continue
            for subject in subjects:
                applied.add(f"{verb}:{subject}")
                if verb == "do_not_reveal":
                    withheld.append({"rule": verb, "subject": subject, "count": 1})
                elif verb == "ignore":
                    mapped = (
                        ["speech", "transcript", "speaker-identity"]
                        if subject == "speech"
                        else [subject]
                    )
                    withheld.extend(
                        {"rule": verb, "subject": value, "count": 1} for value in mapped
                    )
                elif verb == "coarsen":
                    # Old free-form claims cannot be rounded reliably. Carry
                    # the rule and withhold location prose; structured event
                    # coordinates were already excluded from evidence packets.
                    withheld.append({"rule": verb, "subject": subject, "count": 1})
        if applied:
            block["rules_applied"] = sorted(applied)
        if withheld:
            unique: dict[tuple[str, str], dict[str, Any]] = {}
            for item in withheld:
                key = (str(item.get("rule") or ""), str(item.get("subject") or ""))
                if key != ("", ""):
                    unique[key] = item
            block["withheld"] = list(unique.values())
        governed["covenant"] = block
        return governed

    def conversation_event(req: ConversationAskRequest, request: Request) -> dict[str, Any]:
        event: dict[str, Any] | None = None
        if req.conversation_id:
            try:
                stored = conversations.get(req.conversation_id)
            except FileNotFoundError as exc:
                raise HTTPException(
                    status_code=404,
                    detail=f"unknown conversation: {req.conversation_id}",
                ) from exc
            if conversations.contains_local(stored):
                require_local_admin(request)
            candidate = stored.get("event") if isinstance(stored, dict) else None
            event = dict(candidate) if isinstance(candidate, dict) else None
            supplied_id = req.event_id
            if supplied_id is None and isinstance(req.event, dict):
                supplied_id = str(req.event.get("id") or "") or None
            anchor_id = str(
                stored.get("anchor_event_id") or stored.get("event_id") or ""
            )
            if supplied_id and str(supplied_id) != anchor_id:
                raise HTTPException(
                    status_code=409,
                    detail=f"conversation {req.conversation_id} is anchored to event {anchor_id}",
                )
            if isinstance(req.event, dict):
                supplied_policy = str(
                    req.event.get("raw_audio_policy") or "external_ref"
                )
                supplied_snapshot = redact_event_audio_for_policy(
                    dict(req.event), supplied_policy
                )
                if _stable_json_hash(supplied_snapshot) != _stable_json_hash(
                    event or {}
                ):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"conversation {req.conversation_id} is anchored to an immutable "
                            "listening-event snapshot"
                        ),
                    )
        elif req.event_id:
            event = find_listening_event(req.event_id)
            if event is None:
                raise HTTPException(
                    status_code=404, detail=f"unknown listening event: {req.event_id}"
                )
        elif isinstance(req.event, dict):
            supplied = dict(req.event)
            supplied_id = str(supplied.get("id") or "").strip()
            # Full event payloads remain a compatibility ingress for hosts,
            # but once this daemon knows an event id its canonical snapshot is
            # authoritative. Caller text cannot replace listening evidence.
            event = find_listening_event(supplied_id) if supplied_id else None
            if event is None:
                event = supplied
        elif isinstance(background.state.latest_event, dict):
            event = dict(background.state.latest_event)
        if event is None:
            raise HTTPException(
                status_code=400, detail="conversation requires a listening event"
            )
        event = apply_current_conversation_covenant(event)
        if background.config.incognito:
            event = dict(event)
            event["privacy_mode"] = "incognito"
        return event

    def comparison_events(
        ids: list[str], primary_event_id: object
    ) -> list[dict[str, Any]]:
        values: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in ids[:3]:
            event_id = str(raw or "").strip()
            if not event_id or event_id == str(primary_event_id) or event_id in seen:
                continue
            event = find_listening_event(event_id)
            if event is None:
                raise HTTPException(
                    status_code=404, detail=f"unknown comparison event: {event_id}"
                )
            seen.add(event_id)
            # The active covenant governs every event entering this turn, not
            # only the primary anchor. Otherwise a comparison could reintroduce
            # transcript or other material currently withheld from the user.
            values.append(apply_current_conversation_covenant(event))
        return values

    def conversation_options(
        req: ConversationAskRequest,
        comparisons: list[dict[str, Any]],
    ) -> TurnOptions:
        provider_id = req.provider_id
        if provider_id is None and (
            req.allow_remote_model or req.provider != "local_structured"
        ):
            provider_id = req.provider
        return TurnOptions(
            provider_id=provider_id,
            model_id=req.model_id,
            profile_id=req.profile_id,
            conversation_id=req.conversation_id,
            comparison_events=comparisons,
            include_memory=req.include_memory,
            include_transcript=req.include_transcript,
            include_memory_content=req.include_memory_content,
            allow_targeted_relisten=req.allow_targeted_relisten,
        )

    def apply_perception_roles(settings) -> list[str]:
        notes: list[str] = []
        if str(getattr(local_engine, "profile", "")) == "stub":
            return notes
        for role, model_kind in (
            (ModelRole.FAST_PERCEPTION, "instruct"),
            (ModelRole.DEEP_PERCEPTION, "thinking"),
            (ModelRole.TRANSCRIPTION, "transcription"),
            (ModelRole.MUSIC_ANALYSIS, "music"),
            (ModelRole.TARGETED_RELISTEN, "targeted_relisten"),
        ):
            assignment = settings.roles[role]
            if assignment.provider_id != "oida_moss" or not assignment.model_id:
                continue
            resolved = resolve_moss_model(assignment.model_id)
            if resolved is None:
                notes.append(
                    f"{role.value}: unknown local MOSS model {assignment.model_id}"
                )
                fallback_model = (
                    config.thinking_model
                    if model_kind in {"thinking", "music", "targeted_relisten"}
                    else config.instruct_model
                )
                try:
                    engine.set_model(model_kind, fallback_model)
                except ValueError:
                    pass
                continue
            try:
                engine.set_model(model_kind, resolved)
            except ValueError:
                LOGGER.exception("reasoning role assignment failed for %s", role.value)
                notes.append(f"{role.value}: local model assignment failed")
        return notes

    def record_perception_roles(settings) -> list[str]:
        try:
            notes = apply_perception_roles(settings)
        except Exception:
            LOGGER.exception("reasoning perception role application failed")
            notes = ["perception roles: assignment unavailable"]
        with engine_monitor_lock:
            perception_role_notes[:] = notes
        for note in notes:
            LOGGER.warning("reasoning role assignment was not applied: %s", note)
        return list(notes)

    # Apply durable role choices during daemon construction, before any listen
    # request or optional model prewarm can use the config defaults.
    record_perception_roles(reasoning_settings.load())


    from oida.routes.admin import build_router as build_admin_router
    from oida.routes.gateway_basic import build_router as build_gateway_basic_routers
    from oida.routes.generation_memory import build_router as build_generation_memory_router
    from oida.routes.listening import build_router as build_listening_router
    from oida.routes.native_akouo_live import build_router as build_native_akouo_live_router
    from oida.routes.reasoning_conversation import (
        build_router as build_reasoning_conversation_router,
    )
    from oida.routes.sessions_background import (
        build_router as build_sessions_background_router,
    )
    from oida.specialists.runtime import Specialists

    specialists = Specialists()
    app.state.model_deployments = specialists.registry

    ctx = ServerContext(
        server=sys.modules[__name__],
        logger=LOGGER,
        app=app,
        host=host,
        config=config,
        engine=engine,
        available_models=available_models,
        evidence_manifest=evidence_manifest,
        background=background,
        broadcaster=broadcaster,
        covenant_store=covenant_store,
        listening_identity_store=listening_identity_store,
        operations=operations,
        owner_journal=owner_journal,
        memory=memory,
        live=live,
        sonicfield=sonicfield,
        generations=generations,
        conversations=conversations,
        reasoning=reasoning,
        reasoning_budget=reasoning_budget,
        reasoning_registry=reasoning_registry,
        reasoning_secrets=reasoning_secrets,
        reasoning_settings=reasoning_settings,
        audio_settings=audio_settings,
        openrouter_oauth=openrouter_oauth,
        static_dir=static_dir,
        specialists=specialists,
        engine_status=engine_status,
        start_prewarm=start_prewarm,
        event_stream_response=event_stream_response,
        html_error_response=html_error_response,
        require_local_admin=require_local_admin,
        current_listening_identity_snapshot=current_listening_identity_snapshot,
        prepare_covenant_perception=prepare_covenant_perception,
        resolve_moss_model=resolve_moss_model,
        moss_model_descriptors=moss_model_descriptors,
        enrich_music_id=enrich_music_id,
        human_account_profile=human_account_profile,
        remember_event=remember_event,
        find_listening_event=find_listening_event,
        apply_current_conversation_covenant=apply_current_conversation_covenant,
        conversation_event=conversation_event,
        comparison_events=comparison_events,
        conversation_options=conversation_options,
        apply_perception_roles=apply_perception_roles,
        record_perception_roles=record_perception_roles,
        perception_role_notes=perception_role_notes,
    )

    admin_router, admin_exports = build_admin_router(ctx)
    ctx.health = admin_exports["health"]
    app.include_router(admin_router)

    gateway_router, basic_router = build_gateway_basic_routers(ctx)
    app.include_router(gateway_router)
    app.include_router(build_sessions_background_router(ctx))
    app.include_router(basic_router)

    listening_router, listening_exports = build_listening_router(ctx)
    ctx.audio_health = listening_exports["audio_health"]
    ctx.execute_listen_event = listening_exports["execute_listen_event"]
    gateway_listen_endpoint = listening_exports["gateway_listen_endpoint"]
    ctx.gateway_listen_endpoint = gateway_listen_endpoint
    app.state.listen_derivative = gateway_listen_endpoint
    validate_listening_selection = listening_exports["validate_listening_selection"]
    app.include_router(listening_router)
    from oida.daw import DawOwner
    from oida.routes.agent_listening import build_router as agent_listening_router

    app.include_router(agent_listening_router(ctx))

    ctx.validate_listening_selection = validate_listening_selection
    ctx.warm_selection = admin_exports["warm_selection"]
    app.state.daw_owner = DawOwner(ctx)

    app.include_router(build_native_akouo_live_router(ctx))

    reasoning_router, reasoning_exports = build_reasoning_conversation_router(ctx)
    ctx.retained_account = reasoning_exports["retained_account"]
    reasoning_models_endpoint = reasoning_exports["reasoning_models_endpoint"]
    reasoning_providers_endpoint = reasoning_exports["reasoning_providers_endpoint"]
    app.include_router(reasoning_router)

    app.include_router(build_generation_memory_router(ctx))

    from oida.source_api import source_router

    def source_preflight(
        source_type, seconds, preset_id, remember, consent_granted=False, *, auditum_candidate=None,
    ):
        if preset_id is not None:
            route_preset("basic" if preset_id in {"auto", "auto-speech"} else preset_id)
        if remember and background.config.incognito:
            raise HTTPException(423, "Private listening cannot retain source records")
        checker = covenant_store.engine()
        if checker is None:
            return
        refusal = (
            checker.refuse_source(source_type)
            or checker.refuse_quiet_hours()
            or checker.refuse_missing_consent(consent_granted=consent_granted is True)
        )
        if refusal:
            raise HTTPException(423, f"source acquisition withheld by active covenant: {refusal}")
        limit = checker.max_window_seconds()
        if seconds is not None and limit is not None and not 0 < seconds <= limit:
            raise HTTPException(423, "source acquisition exceeds covenant window")
        if remember and checker.forbids_retention("memory"):
            raise HTTPException(423, "source remembering withheld by active covenant")
        # Outgoing offers can include retained material even when this owner
        # does not store a new copy. Inspect the final projection in both directions.
        if auditum_candidate is not None:
            for target in ("raw-audio", "location"):
                if checker.forbids_retention(target) and target in auditum_candidate.retained:
                    raise HTTPException(423, f"Auditum {target} retention withheld by active covenant")
            states = auditum_candidate.reconstructability_states
            if checker.forbids_retention("raw-audio"):
                blocked = sorted(
                    states & {"reconstructable_spectral", "invertible_codec_tokens", "unknown"}
                )
                if blocked:
                    raise HTTPException(
                        423,
                        "Auditum reconstructable feature retention withheld by active covenant "
                        f"({', '.join(blocked)})",
                    )
            if (checker.forbids_spectral_detail() or checker.forbids_low_res_spectral()) and (
                "low_res_spectral" in states
            ):
                raise HTTPException(
                    423,
                    "Auditum low_res_spectral feature retention withheld by active covenant",
                )
            if checker.forbids_spectral_detail() and auditum_candidate.has_spectral_features:
                raise HTTPException(
                    423,
                    "Auditum spectral feature retention withheld by active covenant",
                )
        return checker

    def unscreened_audio_preflight(source_type, seconds, preset_id, remember, consent_granted=False):
        checker = source_preflight(source_type, seconds, preset_id, remember, consent_granted)
        if checker and checker.speech_privacy_rule():
            raise HTTPException(423, "Use the screened local listening gateway")
        return checker

    from oida.routes.analysis import build_router as analysis_router
    app.include_router(analysis_router(specialists, operations, covenant_store, unscreened_audio_preflight, broadcaster, state=app.state))

    from oida.transposition import transposition_router

    def native_preflight(source_type, seconds, preset_id, remember, consent_granted=False):
        checker = unscreened_audio_preflight(source_type, seconds, preset_id, remember, consent_granted)
        if checker and checker.forbids_spectral_detail():
            raise HTTPException(423, "Spectral detail withheld by active covenant")
        return checker

    def transposition_preflight(source_type, seconds, preset_id, remember, consent_granted=False):
        checker = native_preflight(source_type, seconds, preset_id, remember, consent_granted)
        if checker is not None and checker.forbids_retention("raw-audio"):
            raise HTTPException(
                423, "audio derivative retention withheld by active covenant"
            )

    app.include_router(
        transposition_router(
            config.data_dir, operations, owner_journal, transposition_preflight
        )
    )

    from oida.agent_native import native_router

    native_routes, native_listen = native_router(
        operations,
        owner_journal,
        native_preflight,
        transposition_preflight,
        lambda: background.config.incognito,
        lambda: apply_current_conversation_covenant({}).get("covenant", {}),
    )
    ctx.source_preflight = source_preflight
    ctx.native_listen = native_listen
    app.include_router(native_routes)

    from oida.ensemble_runtime import runtime_router

    app.include_router(
        runtime_router(operations, owner_journal, source_preflight, reasoning)
    )
    # Shared-store history view (the akousmata library, embedded); optional.
    try:
        from .akousmata_view import build_akousmata_router

        app.include_router(build_akousmata_router(source_preflight, covenant_store=covenant_store))
    except (ImportError, RuntimeError):
        pass  # akousma package not installed; oída still boots without the view

    from oida.record_exchange import exchange_router

    app.include_router(
        exchange_router(operations, owner_journal, source_preflight, covenant_store=covenant_store)
    )
    from oida.reasoning_workspace import Workspace, workspace_router

    def workspace_event_policy(event):
        event = apply_current_conversation_covenant(event)
        if background.config.incognito:
            event = {**event, "privacy_mode": "incognito"}
        return event

    reasoning_workspace = Workspace(
        owner_journal,
        conversations,
        reasoning,
        reasoning_settings,
        operations,
        workspace_event_policy,
        public=sonicfield.public,
        acoustic_reader=find_listening_event,
    )
    source_shutdown_callbacks.append(reasoning_workspace.close)
    app.include_router(
        workspace_router(
            reasoning_workspace,
            reasoning_providers_endpoint,
            reasoning_models_endpoint,
            require_local_admin,
            reasoning_budget.invalidate_probes,
        )
    )
    from oida.research_bridge import research_router

    app.include_router(research_router())
    from oida.agent_reports import retained_report_router

    app.include_router(
        retained_report_router(operations, owner_journal, source_preflight)
    )
    from oida.digital_sectors import sector_router

    app.include_router(
        sector_router(
            operations,
            owner_journal,
            native_preflight,
            os.environ.get("OIDA_MASA_VALIDATOR_MODULE"),
        )
    )

    from oida.device_inputs import input_router

    app.include_router(input_router(live, source_shutdown_callbacks, covenant_store=covenant_store))
    app.include_router(
        source_router(
            config.data_dir,
            lambda payload: gateway_listen_endpoint(
                GatewayListenRequest.model_validate(payload)
            ),
            unscreened_audio_preflight,
            shutdown_callbacks=source_shutdown_callbacks,
            journal=owner_journal,
            operations=operations,
            validate_listening=validate_listening_selection,
            retention_forbidden=lambda: background.config.incognito or bool(
                (checker := covenant_store.engine())
                and (
                    checker.forbids_retention("raw-audio")
                    or checker.forbids_retention("memory")
                )
            ),
            scanned_roots=(uploads_dir(),),
        )
    )

    from oida.representation_api import build_router as representation_router
    from oida.textual_budget import execution_budget
    from akousma import default_store_path as representation_memory_root
    app.include_router(representation_router(
        data_dir=config.data_dir, memory_root=representation_memory_root,
        workspace_ref=workspace_id or "oida-local", actor_ref="owner:" + (workspace_id or "oida-local"),
        registry_factory=reasoning_registry, require_admin=require_local_admin,
        legacy_covenant=covenant_store.engine,
        execution_budget_factory=execution_budget,
    ))

    return app




_app_singleton = None


def __getattr__(name: str) -> Any:
    # Build the FastAPI app lazily. Importing this module (tests, tooling, the CLI
    # entrypoint) must not construct the MOSS engine or mutate sys.path at import time.
    # `uvicorn oida.server:app` still resolves `app` through this hook on first access.
    if name == "app":
        global _app_singleton
        if FastAPI is None:
            return None
        if _app_singleton is None:
            _app_singleton = create_app()
        return _app_singleton
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the oida localhost perception daemon."
    )
    parser.add_argument(
        "--profile", default=None, choices=["mac-mps", "cuda-server", "stub"]
    )
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", default=None, type=int)
    args = parser.parse_args()
    config = load_config(profile=args.profile, host=args.host, port=args.port)
    import uvicorn

    uvicorn.run(
        create_app(profile=config.profile, host=config.host, port=config.port),
        host=config.host,
        port=config.port,
    )


if __name__ == "__main__":
    main()
