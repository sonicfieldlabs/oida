from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from akouo_contract.router import route as owner_route
from harness.types import AKOUO_OWNER, LISTENING_MODES


@dataclass(frozen=True)
class CommandRoute:
    command: str
    modes: list[str]
    recommended_next_mode: str
    summary: str


PLANNING_COMMANDS = frozenset({"/orchestrate"})

# Only the installed owner may supply system guidance. The local Oída
# vocabulary remains a projection over these command and evidence tables.
_COMMANDS = {
    item["name"]: item
    for item in AKOUO_OWNER["commands"]
    if item["name"] not in PLANNING_COMMANDS
}
_EVIDENCE = {item["level"]: item for item in AKOUO_OWNER["evidence_ladder"]}
EVIDENCE_LEVELS = tuple(_EVIDENCE)
_COMPARATIVE = [
    m
    for m in LISTENING_MODES
    if m not in {"agent-native-listening", "sovereign-listening"}
]


def _command(command: str) -> dict:
    if command not in _COMMANDS:
        raise ValueError(
            f"unknown AKOUO command: {command}. Valid commands: {', '.join(_COMMANDS)}"
        )
    return _COMMANDS[command]


def normalize_evidence_level(level: str) -> str:
    # Legacy callers only declared availability. No decoding or measurement
    # can be inferred from this statement.
    if level == "audio_available":
        return "none"
    if level not in _EVIDENCE:
        raise ValueError(f"Unknown AKOÚŌ evidence level: {level}")
    return level


def _resolved_chain(
    command: str, *, prompt: str, audio_inspection: bool, object_name: str = ""
) -> tuple[list[dict], str]:
    spec = _command(command)
    slots = spec["chain"]
    draft = owner_route(
        prompt=prompt,
        object_name=object_name,
        input_type="audio_file",
        command=command,
        audio_inspection=audio_inspection,
    )
    result = []
    for slot in slots:
        role, skill = slot["role"], slot["skill"]
        if skill == "router-selected":
            skill = draft[role]
        if skill == "all-listening-modes":
            for i, mode in enumerate(_COMPARATIVE):
                result.append(
                    {
                        "mode": mode,
                        "role": "primary" if i == 0 else "optional",
                        "reason": "Comparative listening mode.",
                    }
                )
        elif skill in LISTENING_MODES and not any(
            item["mode"] == skill for item in result
        ):
            result.append(
                {"mode": skill, "role": role, "reason": f"{role} for {command}."}
            )
    if not result:
        # /route and /reference have no perception passes. Their routing plan
        # describes the next listening, not already executed observations.
        result = [
            {
                "mode": draft[role],
                "role": role,
                "reason": "Suggested by the AKOÚŌ router.",
            }
            for role in ("primary", "secondary", "corrective")
        ]
    return result, draft["confidence"]


def route_for_command(command: str) -> CommandRoute:
    spec = _command(command)
    chain, _ = _resolved_chain(command, prompt="", audio_inspection=False)
    return CommandRoute(
        command,
        [item["mode"] for item in chain],
        spec["recommended_next_mode"],
        spec["summary"],
    )


COMMAND_ROUTES = {command: route_for_command(command) for command in _COMMANDS}


def available_harness_controls() -> dict[str, object]:
    return {
        "owner_contract": AKOUO_OWNER["contract"],
        "commands": [
            {
                "command": route.command,
                "modes": route.modes,
                "summary": route.summary,
                "recommended_next_mode": route.recommended_next_mode,
                "chain": _COMMANDS[route.command]["chain"],
            }
            for route in COMMAND_ROUTES.values()
        ],
        "modes": LISTENING_MODES,
        "selectable_modes": [
            mode for mode in LISTENING_MODES if mode != "agent-native-listening"
        ],
        "evidence_levels": list(_EVIDENCE),
    }


def claim_permissions_for(
    evidence_level: str, command: str = "/listen"
) -> dict[str, bool]:
    _command(command)
    rung = _EVIDENCE[normalize_evidence_level(evidence_level)]
    overrides = AKOUO_OWNER["command_permission_overrides"].get(command, {})
    return {
        key: overrides.get(key, value)
        for key, value in rung.items()
        if isinstance(value, bool)
    }


def evidence_level_for_path(path: str) -> str:
    if not path or not str(path).strip():
        return "none"
    return "metadata_only"


def evidence_level_for_report(report: dict[str, Any]) -> str:
    if not isinstance(report, dict):
        return "none"
    has_measured = _has_measured_signal(report)
    has_model = _has_available_model_perception(report)
    has_transcript_or_caption = _has_transcript_or_caption(report)
    if has_measured and has_model:
        return "mixed"
    if has_measured:
        return "measured_signal"
    if has_model and has_transcript_or_caption:
        return "transcript_or_caption"
    source = report.get("source") if isinstance(report.get("source"), dict) else {}
    dsp = report.get("dsp") if isinstance(report.get("dsp"), dict) else {}
    if (
        source.get("sr_native")
        or source.get("channels")
        or source.get("duration_s")
        or dsp.get("sampleRate")
        or dsp.get("channelCount")
        or dsp.get("durationSeconds")
    ):
        return "decoded_audio_metadata"
    return "metadata_only" if source or dsp.get("sha256") else "none"


def routing_plan(
    object_listened_to: str,
    command: str = "/listen",
    evidence_level: str = "none",
    *,
    prompt: str = "",
    mode: str | None = None,
) -> dict[str, Any]:
    route = _command(command)
    evidence_level = normalize_evidence_level(evidence_level)
    mode_chain, confidence = _resolved_chain(
        command,
        prompt=prompt,
        object_name=""
        if object_listened_to in {"audio input", "admitted audio", "audio file"}
        else object_listened_to,
        audio_inspection=evidence_level
        in {"decoded_audio_metadata", "measured_signal", "mixed"},
    )
    if mode and mode != "route":
        if mode not in LISTENING_MODES:
            raise ValueError(f"unknown AKOUO listening mode: {mode}")
        mode_chain = [
            {"mode": mode, "role": "primary", "reason": "Explicit operator selection."}
        ]
    return {
        "object_listened_to": object_listened_to,
        "input_type": "audio_file",
        "route_confidence": confidence,
        "evidence_level": evidence_level,
        "mode_chain": mode_chain,
        "claim_permissions": claim_permissions_for(evidence_level, command),
        "agent_handoff": {
            "summary": route["summary"],
            "required_inputs": _required_inputs_for_evidence(evidence_level),
            "forbidden_assumptions": [
                "Do not treat model output as measured signal.",
                "Do not make identity claims from voice-caption dimensions.",
                "Respect each declared input representation and its unknowns.",
            ],
            "recommended_command": command,
        },
        "stop_conditions": [],
    }


def _required_inputs_for_evidence(evidence_level: str) -> list[str]:
    if evidence_level == "mixed":
        return [
            "PerceptionReport.json",
            "audio file path",
            "DSP feature block",
            "model perception block",
        ]
    if evidence_level == "measured_signal":
        return ["audio file path", "DSP feature block"]
    if evidence_level == "transcript_or_caption":
        return ["transcript or caption"]
    if evidence_level == "decoded_audio_metadata":
        return ["audio file path", "decoded audio metadata"]
    if evidence_level == "metadata_only":
        return ["metadata object or path reference"]
    if evidence_level == "prompt_only":
        return ["sound prompt"]
    return []


def _has_measured_signal(report: dict[str, Any]) -> bool:
    dsp = report.get("dsp") if isinstance(report.get("dsp"), dict) else {}
    features = dsp.get("features") if isinstance(dsp.get("features"), dict) else {}
    return bool(features)


def _has_available_model_perception(report: dict[str, Any]) -> bool:
    engine = report.get("engine") if isinstance(report.get("engine"), dict) else {}
    if engine.get("unavailable_reason"):
        return False
    if str(engine.get("profile") or "").lower() == "stub":
        return False
    if _has_transcript_or_caption(report):
        return True
    events = report.get("events")
    if isinstance(events, list) and bool(events):
        return True
    speech = report.get("speech") if isinstance(report.get("speech"), dict) else {}
    music = report.get("music") if isinstance(report.get("music"), dict) else {}
    return bool(speech.get("present") or music.get("present"))


def _has_transcript_or_caption(report: dict[str, Any]) -> bool:
    transcript = (
        report.get("transcript") if isinstance(report.get("transcript"), dict) else {}
    )
    if transcript.get("present"):
        return True
    caption = report.get("caption") if isinstance(report.get("caption"), dict) else {}
    return bool(caption.get("brief") or caption.get("dense"))


def plan_command(
    request: dict[str, Any], command: str = "/orchestrate"
) -> dict[str, Any]:
    if command not in PLANNING_COMMANDS:
        raise ValueError("Unsupported structured planning command")
    from akouo_contract.direction import plan_orchestration

    return plan_orchestration(request)
