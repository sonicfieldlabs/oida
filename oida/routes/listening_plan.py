"""Plan the admitted listening once, then report how far each pass ran."""

from fastapi import HTTPException

from harness.akouo.routing import routing_plan
from harness.types import AKOUO_OWNER
from oida.akouo_skills import resolve_route_skill_ids, skill_manifest


def validate_skills(req, preset_id: str) -> None:
    # Auto selects a preset later. Validate explicit IDs now, then check
    # that the resolved preset still has at least one enabled skill.
    try:
        if preset_id in {"auto", "auto-speech"}:
            if req.enabled_skill_ids is None:
                for skill_id in req.disabled_skill_ids or []:
                    skill_manifest(skill_id)
                return
            preset_id = "basic"
        skills = resolve_route_skill_ids(
            preset_id,
            enabled_skill_ids=req.enabled_skill_ids,
            disabled_skill_ids=req.disabled_skill_ids,
        )
        if "agent-native-listening" in skills:
            raise ValueError(
                "Agent-native listening requires its dedicated gateway route"
            )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def plan_for_report(req, preset):
    # The Music preset shares /listen with General. Its name is context
    # for the owner router, never evidence that the source contains music.
    context = preset.name if preset.id == "music" else ""
    focus = getattr(req, "focus_question", None) or ""
    plan = routing_plan(
        "admitted audio",
        command=preset.akouo_command,
        evidence_level="decoded_audio_metadata",
        prompt=f"{context} {focus}".strip(),
        mode=getattr(req, "listening_mode", None),
    )
    return plan, tuple(item["mode"] for item in plan["mode_chain"])


def attach_plan_receipt(event, req, preset, roles, audio_policy) -> None:
    pass_status = {}
    for name in roles:
        outcomes = audio_policy.dispatches.get(name, set())
        pass_status[name] = (
            "partial" if len(outcomes) > 1 else next(iter(outcomes), "unobservable")
        )
    guided = [status for name, status in pass_status.items() if name != "transcribe"]
    if not guided:
        status = "post_interpretation"
    elif len(set(guided)) > 1:
        status = "partial"
    else:
        status = "executed" if guided[0] == "accepted" else guided[0]
    mode_status = {mode: status for mode in audio_policy.listening_modes}
    skill_status = {}
    for card in event["routes"]:
        details = card["structured"]
        if details.get("akouo_output"):
            details["mode_status"] = mode_status.get(
                details.get("akouo_mode"), "post_interpretation"
            )
        skill_status[card["route_id"]] = details.get("mode_status", "unsupported")
    event["listening_plan"] = {
        "contract": "oida/listening-plan/v1",
        "owner_contract": AKOUO_OWNER["contract"],
        "requested_mode": getattr(req, "listening_mode", None),
        "requested_preset": req.route_preset,
        "resolved_preset": preset.id,
        "command": preset.akouo_command,
        "modes": list(audio_policy.listening_modes),
        "mode_status": mode_status,
        "skill_status": skill_status,
        "pass_roles": roles,
        "pass_status": pass_status,
        "pass_delivery": {
            name: "sent" if name in audio_policy.delivered else "unobservable"
            for name in roles
        },
    }
