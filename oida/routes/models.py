"""Pydantic request models for oída HTTP routes."""

from __future__ import annotations

from typing import Any, Literal

try:
    from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator
except ModuleNotFoundError:  # pragma: no cover - exercised only without deps
    BaseModel = object  # type: ignore[assignment,misc]
    ConfigDict = dict  # type: ignore[assignment,misc]

    def Field(default=None, **_):  # type: ignore[no-redef]
        return default

    PrivateAttr = Field

    def model_validator(**_):  # type: ignore[no-redef]
        return lambda function: function

from harness.akouo.routing import EVIDENCE_LEVELS, normalize_evidence_level
from oida.specialist_contract import MAX_SPECIALISTS, ListeningTask
from oida.listening_identity import MAX_LISTENING_IDENTITY_CHARS
from oida.reasoning.audio_selection import AudioModel
from oida.source_admission import SourceAdmission
from oida.station_aperture import Aperture


class OidaRequest(BaseModel):  # type: ignore[misc,valid-type]
    model_config = ConfigDict(allow_inf_nan=False, strict=True)


class VisualReference(OidaRequest):
    kind: Literal["image","video"]
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    consent: Literal[True]


class PathRequest(OidaRequest):
    path: str
    consent_granted: bool = False
    specialist: Literal["bioacoustics","audio_flamingo","music_flamingo","omni_3b","omni_7b"] | None = None
    deployment: str | None = None
    hop_seconds: float = Field(default=5, ge=1, le=5)
    vectors: bool = False
    spatial: bool = False
    visual: VisualReference | None = None


def specialist_listen(ctx, req, task, question=None):
    return ctx.gateway_listen_endpoint(GatewayListenRequest(
        path=req.path, route_preset="signal", response_mode="full",
        focus_question=question, specialist_tasks=[task],
        specialist_deployments={task:req.deployment} if req.deployment else {},
        hop_seconds=req.hop_seconds, vectors=req.vectors, spatial=req.spatial,
        visual=req.visual, consent_granted=req.consent_granted,
    ))


class TranscribeRequest(PathRequest):
    timestamps: str = "sentence"
    speech_quality_threshold: float | None = Field(default=None, ge=0, le=5)


class CaptionRequest(PathRequest):
    detail: str = "dense"


class QaRequest(PathRequest):
    question: str
    thinking_budget: int | None = Field(default=None, ge=0)
    context: str | None = None


class ConversationAskRequest(OidaRequest):
    question: str = Field(min_length=1, max_length=16_000)
    event: dict[str, object] | None = None
    event_id: str | None = None
    conversation_id: str | None = None
    include_memory: bool = True
    allow_remote_model: bool = False
    provider: str = "local_structured"
    provider_id: str | None = None
    model_id: str | None = None
    profile_id: str | None = None
    comparison_event_ids: list[str] = Field(default_factory=list, max_length=3)
    allow_targeted_relisten: bool | None = None
    include_transcript: bool | None = None
    include_memory_content: bool | None = None


class ConversationCommitRequest(OidaRequest):
    prepare_token: str = Field(min_length=16, max_length=512)
    response: dict[str, object] | str


class ReasoningCredentialRequest(OidaRequest):
    credential: str = Field(min_length=1, max_length=65_536)


class GenerationPromptRequest(OidaRequest):
    event: dict[str, object] | None = None
    intent: str = "transform"
    prompt: str | None = None
    negative_prompt: str | None = None
    adapter: str = "prompt_only"
    duration_s: float | None = Field(default=None, gt=0, le=600)
    generate: bool = False


class GenerationRelistenRequest(OidaRequest):
    consent_granted: bool = False
    generation_id: str
    path: str
    route_preset: str = "basic"
    enabled_skill_ids: list[str] | None = None
    disabled_skill_ids: list[str] | None = None
    privacy_mode: str = "session"
    remember: bool = False


class ThinkRequest(PathRequest):
    instruction: str
    thinking_budget: int | None = Field(default=None, ge=0)


class ReportRequest(PathRequest):
    profile: str = "default"


class ListenEventRequest(PathRequest):
    # Set only by the local pre-storage gate. Never accepted from a client.
    _speech_screening: str | None = PrivateAttr(default=None)
    _daw_authorized: bool = PrivateAttr(default=False)
    aperture: Aperture | None = None
    specialist_tasks: list[
        ListeningTask
    ] = Field(default_factory=list, max_length=MAX_SPECIALISTS)
    # T5: explicit specialist deployment per task; task-only selections keep
    # the owner's configured default. An unknown deployment is reported
    # unavailable in its lane; nothing is substituted.
    specialist_deployments: dict[
        ListeningTask, str
    ] = Field(default_factory=dict, max_length=MAX_SPECIALISTS)
    speech_vad: bool = True
    speech_alignment: bool = False
    speech_task: Literal["transcribe", "translate"] = "transcribe"
    speech_language: Literal["English", "Spanish", "Portuguese"] | None = None
    live_session_id: str | None = Field(default=None, max_length=120)
    live_start_seconds: float | None = Field(default=None, ge=0, le=86400000)
    audio_model: AudioModel | None = None
    model_id: str | None = Field(default=None, min_length=1, max_length=256)
    listening_mode: str | None = Field(default=None, min_length=1, max_length=100)
    source_admission: SourceAdmission | None = None
    listening_access: dict[str, Any] | None = None
    spectral_request: dict[str, Any] | None = None
    route_preset: str = "basic"
    # With route_preset "auto", whether the audio decision may send a speaking excerpt to the
    # speech route (which transcribes it). Off: speech is heard on the general route.
    allow_speech_route: bool = False
    enabled_skill_ids: list[str] | None = None
    disabled_skill_ids: list[str] | None = None
    privacy_mode: str = "session"
    source_type: str = "file"
    source_label: str | None = None
    device_id: str | None = None
    raw_audio_policy: str | None = None
    allow_external_audio: bool = Field(default=False, strict=True)
    allow_external_speech: bool = Field(default=False, strict=True)
    allow_external_text: bool = Field(default=False, strict=True)
    allow_external_memory: bool = Field(default=False, strict=True)
    # spec v1.2 capture semantics: how this listen was triggered relative to
    # time (past = ring-buffer slice before the trigger, future = window
    # recorded after it, live = open-ended) and where it was heard.
    capture_direction: str | None = None
    capture_seconds: float | None = Field(default=None, ge=0, le=86_400)
    capture_trigger: str | None = None
    location: dict[str, Any] | None = None
    # spec v1.3 sovereignty: pin a named covenant for this listen; None uses
    # the active covenant; the layer is empty by default.
    covenant: str | None = None
    # Opt-in only. The UI exposes this beside Music mode; other routes ignore
    # it so recognition cannot be enabled accidentally by a stale client.
    song_id: bool = False
    passes: (
        list[Literal["transcribe", "events", "caption", "speech", "music"]] | None
    ) = None
    context_refs: list[str] | None = Field(default=None, max_length=7)
    focus_question: str | None = Field(default=None, max_length=4096)
    expected_source_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    # The caller's bounds on this listening's model passes. `max_new_tokens` is a ceiling under
    # each recipe's own limit; `thinking_budget` is the reasoning a Thinking checkpoint gets
    # before it must answer, ignored by other checkpoints. Absent, the recipes decide, as before.
    max_new_tokens: int | None = Field(default=None, ge=16, le=4096)
    thinking_budget: int | None = Field(default=None, ge=0, le=4096)

    @model_validator(mode="after")
    def budget_leaves_an_answer(self):
        if (
            self.max_new_tokens is not None
            and self.thinking_budget is not None
            and self.thinking_budget >= self.max_new_tokens
        ):
            raise ValueError("thinking_budget must be below max_new_tokens, so an answer has room")
        return self


class AudioProbeRequest(BaseModel):
    model_id: str | None = None
    operation_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,80}$")


class GatewayListenRequest(ListenEventRequest):
    native_options: dict[str, Any] | None = None
    retain_library_audio: bool = False
    library_parent_sound_id: str | None = Field(
        default=None, min_length=1, max_length=256
    )
    # Finding P1-02. Kinship oída cannot observe: that this listening reviews a
    # sound generated from an earlier account. Only the caller knows it, and
    # without this the join lives in the caller's run receipt where no exporter
    # can reach it. Validated and recorded by apply_declared_lineage, which
    # refuses an unrecognised relation type rather than coercing it.
    declared_lineage: dict[str, Any] | None = None
    # The moves of a listening loop that produced this listening, declared by the host that runs
    # the loop (earworm/listening-circuit/v1). Validated before listening and again against the
    # record it is written with; it requires remember.
    declared_circuit: dict[str, Any] | None = None
    response_mode: Literal["full", "summary"] = "summary"
    ephemeral_delivery: bool = False
    operation_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    # A caller's hard deadline, in epoch seconds. Absent, admitted work runs to completion,
    # as before. Present, the operation stops at its next checkpoint or inside a model
    # generation once it passes, and discards partial output.
    deadline_at: float | None = Field(default=None, gt=0)
    remember: bool = False
    user_notes: str | None = None
    human_listener_id: str | None = None
    human_display_name: str | None = None
    tags: list[str] = Field(default_factory=list)


class GatewayWindowRequest(GatewayListenRequest):
    wav_subtype: Literal["FLOAT", "PCM_16"] = "FLOAT"
    start_seconds: float = Field(default=0.0, ge=0, le=86400)
    seconds: float = Field(default=10.0, gt=0, le=60)


class GatewayHarnessRequest(OidaRequest):
    perception: dict[str, Any]
    route_preset: str = "basic"
    command: str | None = None
    question: str | None = None
    remember: bool = False
    privacy_mode: str = "session"
    raw_audio_policy: str = "not_stored"
    enabled_skill_ids: list[str] | None = None
    disabled_skill_ids: list[str] | None = None


class GatewayRouteRequest(OidaRequest):
    object_listened_to: str = Field(default="audio input", min_length=1)
    command: str = "/route"
    evidence_level: str = Field(
        default="none",
        description="AKOÚŌ evidence level. Legacy audio_available maps to none.",
        json_schema_extra={"enum": [*EVIDENCE_LEVELS, "audio_available"]},
    )

    @model_validator(mode="after")
    def canonical_evidence(self):
        self.evidence_level = normalize_evidence_level(self.evidence_level)
        return self


class ListenEventRerunRequest(OidaRequest):
    consent_granted: bool = False
    event: dict[str, object] | None = None
    path: str | None = None
    route_preset: str = "basic"
    enabled_skill_ids: list[str] | None = None
    disabled_skill_ids: list[str] | None = None
    privacy_mode: str | None = None
    raw_audio_policy: str | None = None
    allow_external_audio: bool = Field(default=False, strict=True)
    allow_external_speech: bool = Field(default=False, strict=True)
    allow_external_text: bool = Field(default=False, strict=True)
    allow_external_memory: bool = Field(default=False, strict=True)
    remember: bool = False
    comparison_signal_fields: list[str] | None = None
    comparison_min_abs_signal_delta: float | None = Field(default=None, ge=0)
    comparison_changed_only: bool = False


class MossAnalysisRequest(PathRequest):
    mode: str = "environment"
    thinking_budget: int | None = Field(default=None, ge=0)


class AkouoHarnessRequest(PathRequest):
    command: str = "/listen"
    mode: str | None = None
    question: str | None = None
    validate_output: bool = Field(False, alias="validate")


class LiveStartRequest(OidaRequest):
    consent_granted: bool = False
    ring_seconds: float = Field(default=60.0, ge=1, le=3600)
    vad_threshold_dbfs: float = Field(default=-45.0, ge=-160, le=0)
    source_type: str = "live_input"
    source_label: str | None = None
    device_id: str | None = None


class LiveSessionRequest(OidaRequest):
    session_id: str


class CaptureControls(OidaRequest):
    consent_granted: bool = False
    audio_model: AudioModel | None = None
    model_id: str | None = Field(default=None, min_length=1, max_length=256)
    listening_mode: str | None = Field(default=None, min_length=1, max_length=100)
    focus_question: str | None = Field(default=None, max_length=4096)


class LiveCaptureRequest(CaptureControls):
    session_id: str
    seconds: float = Field(default=10.0, gt=0, le=3600)
    end_seconds: float | None = Field(default=None, gt=0, le=86400000)
    analyze: bool = False
    route_preset: str = "basic"
    enabled_skill_ids: list[str] | None = None
    disabled_skill_ids: list[str] | None = None
    song_id: bool = False


class CovenantSaveRequest(OidaRequest):
    name: str
    text: str
    activate: bool = False


class CovenantActivateRequest(OidaRequest):
    name: str | None = None


class WarmSelectionRequest(OidaRequest):
    operation_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    audio_model: AudioModel
    deadline_at: float | None = Field(default=None, gt=0)


class ListeningIdentitySaveRequest(OidaRequest):
    text: str = Field(default="", max_length=MAX_LISTENING_IDENTITY_CHARS)
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    expected_document_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")


class MemoryRememberRequest(OidaRequest):
    event: dict[str, object]
    user_notes: str | None = None
    human_listener_id: str | None = None
    human_display_name: str | None = None
    tags: list[str] = Field(default_factory=list)


class MemoryForgetRequest(OidaRequest):
    trace_id: str


class HumanListeningRememberRequest(OidaRequest):
    machine_akousma_id: str
    note: str
    human_listener_id: str | None = None
    human_display_name: str | None = None


class MemorySimilarRequest(OidaRequest):
    event: dict[str, object] | None = None
    trace_id: str | None = None
    limit: int = 5


class BackgroundConfigRequest(OidaRequest):
    updates: dict[str, object] = Field(default_factory=dict)


class BackgroundHistoryPinRequest(OidaRequest):
    event_id: str
    pinned: bool = True


class BackgroundHistoryBatchPinRequest(OidaRequest):
    event_ids: list[str] = Field(default_factory=list)
    pinned: bool = True


class BackgroundHistoryClearRequest(OidaRequest):
    keep_pinned: bool = True


class BackgroundHistoryArchiveRequest(OidaRequest):
    event_ids: list[str] = Field(default_factory=list)
    label: str | None = None


class BackgroundCaptureRequest(CaptureControls):
    session_id: str | None = None
    seconds: float | None = Field(default=None, gt=0, le=3600)
    route_preset: str | None = None
    enabled_skill_ids: list[str] | None = None
    disabled_skill_ids: list[str] | None = None
    remember: bool = False
    song_id: bool = False


class NativeSystemAudioAnalyzeRequest(CaptureControls):
    path: str
    operation_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    route_preset: str = "basic"
    enabled_skill_ids: list[str] | None = None
    disabled_skill_ids: list[str] | None = None
    privacy_mode: str = "ephemeral"
    source_label: str = "Native system audio"
    duration_s: float | None = Field(default=None, gt=0, le=3600)
    remember: bool = False
    source_route: dict[str, object] | None = None
    capture_direction: str | None = None
    capture_trigger: str | None = None
    song_id: bool = False


class NativeSystemAudioCleanupRequest(OidaRequest):
    delete_all: bool = False
    dry_run: bool = False
    max_age_hours: float | None = Field(default=None, ge=0, strict=True)
    max_files: int | None = Field(default=None, ge=0, strict=True)


class RawAudioWipeRequest(OidaRequest):
    delete_all: bool = False
    dry_run: bool = False
    max_age_hours: float | None = Field(default=None, ge=0, strict=True)
    max_files: int | None = Field(default=None, ge=0, strict=True)
    include_legacy: bool = False


class SonicFieldExploreRequest(OidaRequest):
    event: dict[str, object] | None = None
    query: str | None = None
    limit_per_surface: int = 5


class CaptureRequestBody(CaptureControls):
    seconds: float | None = Field(default=None, gt=0, le=3600)
    route_preset: str | None = None
    direction: str | None = None
    source: str | None = None
    enabled_skill_ids: list[str] | None = None
    song_id: bool = False


class CaptureRequestClaimBody(OidaRequest):
    id: str | None = None


class SessionCreateRequest(OidaRequest):
    name: str | None = None


class SessionRenameRequest(OidaRequest):
    name: str


class EventRenameRequest(OidaRequest):
    title: str


class EngineModelBody(OidaRequest):
    model_kind: str = "instruct"
    model: str


class SonicFieldRevealRequest(OidaRequest):
    path: str
