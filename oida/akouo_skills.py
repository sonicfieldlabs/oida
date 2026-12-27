from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from harness.types import AKOUO_OWNER, LISTENING_MODES
from oida.contracts import to_dict

ListeningMode = Literal[
    "basic",
    "speech",
    "music",
    "soundscape",
    "signal",
    "material",
    "ecological",
    "spectral",
    "comparative",
    "generative",
    "experimental",
    "agent-native-listening",
]


AKOUO_CONTRACT_VERSION = "v0.9"
AKOUO_PUBLIC_COMMANDS = [
    cmd["name"] for cmd in AKOUO_OWNER["commands"] if cmd["name"] != "/orchestrate"
]

# Local cards and the upstream listening modes are separate vocabularies.
# No output is attached for an absent mapping or a mode outside this reading.
SKILL_MODES = {
    "basic-listener": "acoulogical-object-listening",
    "spectral-cartographer": "signal-inspection-listening",
    "signal-health": "signal-inspection-listening",
    "material-gesture": "material-event-listening",
    "soundscape-ecology": "ecological-posthuman-listening",
    "musicological-listener": "musical-aesthetic-listening",
    "speech-route": "voice-speech-listening",
    "comparative-memory": "memory-lineage-listening",
    "extended-spectrum-caution": "signal-inspection-listening",
    "agent-native-listening": "agent-native-listening",
}


@dataclass(frozen=True)
class ListeningSkillManifest:
    id: str
    name: str
    version: str
    description: str
    listening_mode: ListeningMode
    input_requirements: dict[str, Any]
    model_requirements: list[str]
    memory_policy: Literal["none", "read", "write", "read_write"]
    output_schema: dict[str, Any] | None = None
    ui_card: str | None = None
    enabled_by_default: bool = True


@dataclass(frozen=True)
class RoutePreset:
    id: str
    name: str
    description: str
    skill_ids: list[str]
    akouo_command: str
    direct_moss_modes: list[str] = field(default_factory=list)
    # Which MOSS perception passes this route runs (subset of
    # transcribe/events/caption/speech/music). Fewer passes = faster listen;
    # DSP always runs. Empty list = DSP-only route.
    moss_passes: list[str] = field(default_factory=lambda: ["caption"])
    enabled_by_default: bool = True


SKILL_MANIFEST_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://sonic-field.local/oida/akouo-listening-skill.schema.json",
    "title": "AKOUO Listening Skill Manifest",
    "type": "object",
    "required": [
        "id",
        "name",
        "version",
        "description",
        "listening_mode",
        "input_requirements",
        "model_requirements",
        "memory_policy",
        "enabled_by_default",
    ],
    "properties": {
        "id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]*$"},
        "name": {"type": "string", "minLength": 1},
        "version": {"type": "string", "minLength": 1},
        "description": {"type": "string", "minLength": 1},
        "listening_mode": {
            "type": "string",
            "enum": [
                "basic",
                "speech",
                "music",
                "soundscape",
                "signal",
                "material",
                "ecological",
                "spectral",
                "comparative",
                "generative",
                "experimental",
                "agent-native-listening",
            ],
        },
        "input_requirements": {
            "type": "object",
            "properties": {
                "minDurationMs": {"type": "number", "minimum": 0},
                "maxDurationMs": {"type": "number", "minimum": 0},
                "requiresStereo": {"type": "boolean"},
                "preferredSampleRate": {"type": "number", "minimum": 1},
                "acceptsFile": {"type": "boolean"},
                "acceptsStream": {"type": "boolean"},
            },
            "additionalProperties": True,
        },
        "model_requirements": {"type": "array", "items": {"type": "string"}},
        "memory_policy": {"type": "string", "enum": ["none", "read", "write", "read_write"]},
        "output_schema": {"type": ["object", "null"]},
        "ui_card": {"type": ["string", "null"]},
        "enabled_by_default": {"type": "boolean"},
    },
    "additionalProperties": False,
}


ROUTE_PRESET_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://sonic-field.local/oida/akouo-route-preset.schema.json",
    "title": "AKOUO Route Preset",
    "type": "object",
    "required": ["id", "name", "description", "skill_ids", "akouo_command", "direct_moss_modes", "moss_passes", "enabled_by_default"],
    "properties": {
        "id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]*$"},
        "name": {"type": "string", "minLength": 1},
        "description": {"type": "string", "minLength": 1},
        "skill_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "akouo_command": {"type": "string", "pattern": "^/"},
        "direct_moss_modes": {"type": "array", "items": {"type": "string"}},
        "pass_roles": {"type": ["object", "null"], "additionalProperties": {"type": "string"}},
        "decided_by": {"type": ["string", "null"]},
        "moss_passes": {
            "type": "array",
            "items": {"type": "string", "enum": ["transcribe", "events", "caption", "speech", "music"]},
        },
        "enabled_by_default": {"type": "boolean"},
    },
    "additionalProperties": False,
}


SKILLS: list[ListeningSkillManifest] = [
    ListeningSkillManifest(
        id='agent-native-listening', name='Agent-native listening', version='0.10.0',
        description='Canonical AKOUO native measurement interpretation with host-validated evidence, clocks and apertures.',
        listening_mode='agent-native-listening', input_requirements={'audio': True},
        model_requirements=[], memory_policy='none', enabled_by_default=False,
    ),
    ListeningSkillManifest(
        id="basic-listener",
        name="Basic Listener",
        version="0.1",
        description="Default first pass over the sound as sound, preserving uncertainty and suggesting deeper routes.",
        listening_mode="basic",
        input_requirements={"acceptsFile": True, "acceptsStream": True},
        model_requirements=["moss-audio"],
        memory_policy="write",
        ui_card="summary",
    ),
    ListeningSkillManifest(
        id="spectral-cartographer",
        name="Spectral Cartographer",
        version="0.1",
        description="Maps energy bands, tonal/noise balance, centroid, rolloff, flatness, and spectral limits.",
        listening_mode="spectral",
        input_requirements={"acceptsFile": True, "acceptsStream": True},
        model_requirements=["oida-dsp"],
        memory_policy="write",
        ui_card="signal-features",
    ),
    ListeningSkillManifest(
        id="signal-health",
        name="Signal Health Listener",
        version="0.1",
        description="Surfaces clipping, silence, loudness, channel balance, onset density, and routing-health clues.",
        listening_mode="signal",
        input_requirements={"acceptsFile": True, "acceptsStream": True},
        model_requirements=["oida-dsp"],
        memory_policy="write",
        ui_card="diagnostics",
    ),
    ListeningSkillManifest(
        id="material-gesture",
        name="Material Gesture Listener",
        version="0.1",
        description="Frames events as possible material interactions, gestures, resonances, and processes.",
        listening_mode="material",
        input_requirements={"acceptsFile": True, "acceptsStream": True},
        model_requirements=["moss-audio", "oida-dsp"],
        memory_policy="write",
        ui_card="hypotheses",
    ),
    ListeningSkillManifest(
        id="soundscape-ecology",
        name="Soundscape Ecology Listener",
        version="0.1",
        description="Interprets environmental relationships, foreground/background layers, and ecological categories.",
        listening_mode="ecological",
        input_requirements={"acceptsFile": True, "acceptsStream": True},
        model_requirements=["moss-audio", "akouo"],
        memory_policy="write",
        ui_card="soundscape",
    ),
    ListeningSkillManifest(
        id="musicological-listener",
        name="Musicological Listener",
        version="0.1",
        description="Analyzes musical texture, instrumentation hypotheses, tempo feel, structure, and production traits.",
        listening_mode="music",
        input_requirements={"acceptsFile": True, "acceptsStream": True},
        model_requirements=["moss-audio", "oida-dsp"],
        memory_policy="write",
        ui_card="music",
        enabled_by_default=False,
    ),
    ListeningSkillManifest(
        id="speech-route",
        name="Speech Route",
        version="0.1",
        description="Speech transcript and paralinguistic dimensions, kept as one listening route rather than the product center.",
        listening_mode="speech",
        input_requirements={"acceptsFile": True, "acceptsStream": True},
        model_requirements=["moss-audio"],
        memory_policy="write",
        ui_card="speech",
        enabled_by_default=False,
    ),
    ListeningSkillManifest(
        id="comparative-memory",
        name="Comparative Memory Listener",
        version="0.1",
        description="Compares the current event with selected Akousmata traces when memory is enabled.",
        listening_mode="comparative",
        input_requirements={"acceptsFile": True, "acceptsStream": False},
        model_requirements=["akousmata"],
        memory_policy="read",
        ui_card="memory",
        enabled_by_default=False,
    ),
    ListeningSkillManifest(
        id="extended-spectrum-caution",
        name="Extended Spectrum Caution Listener",
        version="0.1",
        description="Checks whether ultrasonic or infrasonic claims are supportable from sample rate, capture chain, and DSP evidence.",
        listening_mode="experimental",
        input_requirements={"acceptsFile": True, "acceptsStream": True, "preferredSampleRate": 96000},
        model_requirements=["oida-dsp"],
        memory_policy="write",
        ui_card="spectrum-limits",
        enabled_by_default=False,
    ),
    ListeningSkillManifest(
        id="generative-bridge",
        name="Generative Bridge Listener",
        version="0.1",
        description="Turns grounded listening observations into future transformation or synthesis prompts without generating audio itself.",
        listening_mode="generative",
        input_requirements={"acceptsFile": True, "acceptsStream": False},
        model_requirements=["akouo"],
        memory_policy="read_write",
        ui_card="generative-brief",
        enabled_by_default=False,
    ),
]


PRESETS: list[RoutePreset] = [
    RoutePreset(
        id='agent-native', name='Agent-native',
        description='Admitted file aperture and multiwindow DSP; explicit native options and retention required.',
        skill_ids=['agent-native-listening', 'signal-health', 'spectral-cartographer'], akouo_command='/tech',
        moss_passes=[], enabled_by_default=False,
    ),
    RoutePreset(
        id="basic",
        name="General",
        description="Fast first pass: one MOSS caption plus DSP signal facts under AKOÚŌ uncertainty discipline.",
        skill_ids=["basic-listener", "spectral-cartographer", "signal-health"],
        akouo_command="/listen",
        direct_moss_modes=["environment"],
        moss_passes=["caption"],
    ),
    RoutePreset(
        id="field",
        name="Field",
        description="Soundscape/ecology listening for field recordings, rooms, infrastructure, and ambience.",
        skill_ids=["basic-listener", "soundscape-ecology", "material-gesture", "spectral-cartographer"],
        akouo_command="/field",
        direct_moss_modes=["environment", "soundscape"],
        moss_passes=["caption", "events"],
    ),
    RoutePreset(
        id="signal",
        name="Signal",
        description="Technical diagnostics with measured DSP facts only; no model passes.",
        skill_ids=["signal-health", "spectral-cartographer"],
        akouo_command="/tech",
        direct_moss_modes=["sonic_data"],
        moss_passes=[],
    ),
    RoutePreset(
        id="music",
        name="Music",
        description="Musicological and production-oriented listening.",
        skill_ids=["musicological-listener", "spectral-cartographer", "signal-health"],
        akouo_command="/listen",
        direct_moss_modes=["music"],
        moss_passes=["music", "caption"],
    ),
    RoutePreset(
        id="voice",
        name="Voice",
        description="Transcript and speech route with identity caution.",
        skill_ids=["speech-route", "signal-health"],
        akouo_command="/voice",
        direct_moss_modes=["transcribe"],
        moss_passes=["transcribe", "speech"],
    ),
    RoutePreset(
        id="recall",
        name="Recall",
        description="Basic listening plus local Akousmata comparison, read-only (AKOÚŌ v0.6 'recall').",
        skill_ids=["basic-listener", "comparative-memory", "spectral-cartographer"],
        akouo_command="/listen",
        direct_moss_modes=["environment"],
        moss_passes=["caption"],
    ),
    RoutePreset(
        id="remember",
        name="Remember",
        description="Memory route (AKOÚŌ v0.6 /remember): compare against stored akousmata and register the listening into the store.",
        skill_ids=["basic-listener", "comparative-memory", "spectral-cartographer"],
        akouo_command="/remember",
        direct_moss_modes=["environment"],
        moss_passes=["caption"],
    ),
    RoutePreset(
        id="deep",
        name="Deep",
        description="Full perception report: every MOSS pass (transcript, events, caption, speech, music) plus DSP.",
        skill_ids=["basic-listener", "spectral-cartographer", "signal-health", "material-gesture", "soundscape-ecology"],
        akouo_command="/full-ear",
        direct_moss_modes=["environment", "soundscape"],
        moss_passes=["transcribe", "events", "caption", "speech", "music"],
    ),
    RoutePreset(
        id="extended-spectrum",
        name="Extended Spectrum",
        description="DSP-first route that explains sample-rate and capture-chain limits before any ultrasonic or infrasonic interpretation.",
        skill_ids=["signal-health", "spectral-cartographer", "extended-spectrum-caution"],
        akouo_command="/tech",
        direct_moss_modes=["sonic_data"],
        moss_passes=[],
        enabled_by_default=False,
    ),
    RoutePreset(
        id="generative",
        name="Generative",
        description="Grounded prompt-bridge route for future sound-generation or transformation systems.",
        skill_ids=["basic-listener", "material-gesture", "generative-bridge"],
        akouo_command="/listen",
        direct_moss_modes=["environment"],
        moss_passes=["caption", "events"],
        enabled_by_default=False,
    ),
]


def skill_manifest(skill_id: str) -> ListeningSkillManifest:
    for skill in SKILLS:
        if skill.id == skill_id:
            return skill
    valid = ", ".join(skill.id for skill in SKILLS)
    raise ValueError(f"unknown listening skill: {skill_id}. Valid skills: {valid}")


# Pre-v0.6 preset ids, kept as aliases so saved configs, sessions, and older
# clients keep resolving after the upstream-aligned rename.
LEGACY_PRESET_ALIASES = {
    "environment": "field",
    "speech": "voice",
    "memory": "recall",
}


def route_preset(preset_id: str) -> RoutePreset:
    preset_id = LEGACY_PRESET_ALIASES.get(preset_id, preset_id)
    for preset in PRESETS:
        if preset.id == preset_id:
            return preset
    valid = ", ".join(preset.id for preset in PRESETS)
    raise ValueError(f"unknown route preset: {preset_id}. Valid presets: {valid}")


def resolve_route_skill_ids(
    preset_id: str,
    *,
    enabled_skill_ids: list[str] | None = None,
    disabled_skill_ids: list[str] | None = None,
) -> list[str]:
    preset = route_preset(preset_id)
    if enabled_skill_ids is None:
        skill_ids = list(preset.skill_ids)
    else:
        skill_ids = [_validate_skill_id(skill_id) for skill_id in enabled_skill_ids]
    disabled = {_validate_skill_id(skill_id) for skill_id in disabled_skill_ids or []}
    resolved = [skill_id for skill_id in _dedupe(skill_ids) if skill_id not in disabled]
    if not resolved:
        raise ValueError("at least one AKOUO listening skill must be enabled")
    return resolved


def validate_akouo_manifest() -> list[str]:
    errors: list[str] = []
    skill_ids = [skill.id for skill in SKILLS]
    duplicate_skills = _duplicates(skill_ids)
    if duplicate_skills:
        errors.append(f"duplicate skill id(s): {', '.join(duplicate_skills)}")
    for skill in SKILLS:
        if not skill.id or not skill.name or not skill.description:
            errors.append(f"skill {skill.id or '<missing>'} is missing required text fields")
        if skill.memory_policy not in {"none", "read", "write", "read_write"}:
            errors.append(f"skill {skill.id} has invalid memory policy: {skill.memory_policy}")
        if not isinstance(skill.input_requirements, dict):
            errors.append(f"skill {skill.id} input_requirements must be an object")

    preset_ids = [preset.id for preset in PRESETS]
    duplicate_presets = _duplicates(preset_ids)
    if duplicate_presets:
        errors.append(f"duplicate preset id(s): {', '.join(duplicate_presets)}")
    known = set(skill_ids)
    for skill_id, mode in SKILL_MODES.items():
        if skill_id not in known or mode not in LISTENING_MODES:
            errors.append(f"Invalid AKOÚŌ skill mapping: {skill_id} to {mode}")
    for preset in PRESETS:
        missing = [skill_id for skill_id in preset.skill_ids if skill_id not in known]
        if missing:
            errors.append(f"preset {preset.id} references unknown skill(s): {', '.join(missing)}")
        if not preset.akouo_command.startswith("/"):
            errors.append(f"preset {preset.id} has invalid AKOUO command: {preset.akouo_command}")
        if preset.akouo_command not in AKOUO_PUBLIC_COMMANDS:
            errors.append(f"preset {preset.id} uses a command outside AKOUO {AKOUO_CONTRACT_VERSION}: {preset.akouo_command}")
        invalid_passes = [name for name in preset.moss_passes if name not in {"transcribe", "events", "caption", "speech", "music"}]
        if invalid_passes:
            errors.append(f"preset {preset.id} has invalid MOSS pass(es): {', '.join(invalid_passes)}")
    return errors


def akouo_manifest() -> dict[str, Any]:
    errors = validate_akouo_manifest()
    return {
        "version": "0.9-oida.1",
        "akouo_contract_version": AKOUO_CONTRACT_VERSION,
        "owner_contract": AKOUO_OWNER["contract"],
        "skill_modes": dict(SKILL_MODES),
        "schema_version": "0.1",
        "public_commands": AKOUO_PUBLIC_COMMANDS,
        "schemas": {
            "skill_manifest": SKILL_MANIFEST_SCHEMA,
            "route_preset": ROUTE_PRESET_SCHEMA,
        },
        "valid": not errors,
        "errors": errors,
        "skills": [to_dict(skill) for skill in SKILLS],
        "route_presets": [to_dict(preset) for preset in PRESETS],
        "preset_aliases": dict(LEGACY_PRESET_ALIASES),
    }


def _validate_skill_id(skill_id: str) -> str:
    skill_manifest(skill_id)
    return skill_id


def _dedupe(values: list[str]) -> list[str]:
    seen = set()
    result = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _duplicates(values: list[str]) -> list[str]:
    seen = set()
    duplicates = []
    for value in values:
        if value in seen and value not in duplicates:
            duplicates.append(value)
        seen.add(value)
    return duplicates
