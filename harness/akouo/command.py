from __future__ import annotations

from typing import Any

from harness.akouo.routing import (
    evidence_level_for_report,
    route_for_command,
    routing_plan,
)
from harness.claim_mapper import map_report_to_claims, model_label
from harness.types import SPEECH_EVIDENCE, empty_mediations, empty_risks
from oida.accountable import listening_context_for_report


AKOUO_OUTPUT_VERSION = "0.9"


# The owner taxonomy is closed. Carry Oída's privacy classification in
# evidence_refs on the wire and reconstitute the boolean for local readers.
def _owner_claims(claims: dict) -> dict:
    # map_report_to_claims always creates these dictionaries for this command.
    for group in claims.values():
        for claim in group:
            if claim.pop("speech_content", False):
                claim.setdefault("evidence_refs", []).append(SPEECH_EVIDENCE)
    return claims


def local_claims(claims: dict | None) -> dict:
    return {
        key: [
            {**claim, "speech_content": True}
            if isinstance(claim, dict)
            and SPEECH_EVIDENCE in (claim.get("evidence_refs") or [])
            else claim
            for claim in group
        ]
        for key, group in (claims or {}).items()
        if isinstance(group, list)
    }


def build_apparatus(report: dict[str, Any] | None = None) -> dict[str, Any]:
    """AKOÚŌ apparatus declaration for Oída or a host audio model."""
    report = report if isinstance(report, dict) else {}
    declared = (
        report.get("apparatus") if isinstance(report.get("apparatus"), dict) else None
    )
    if declared:
        apparatus = dict(declared)
        apparatus.setdefault("substrate", "host_audio_model")
        apparatus.setdefault("perception_sources", ["host-supplied audio perception"])
        apparatus.setdefault(
            "known_blind_spots",
            [
                "The host did not declare complete acoustic preprocessing and calibration details."
            ],
        )
        return apparatus
    engine = report.get("engine") if isinstance(report.get("engine"), dict) else {}
    dsp = report.get("dsp") or {}
    source = report.get("source") or {}
    native_rate = dsp.get("sampleRate") or source.get("sr_native")
    native_channels = dsp.get("channelCount") or source.get("channels")
    receipts = [r for r in (engine.get("pass_provenance") or []) if isinstance(r, dict)]
    models = list(
        dict.fromkeys(model_label(r["model"]) for r in receipts if r.get("model"))
    )
    if not models and engine.get("model"):
        models = [model_label(engine["model"])]
    dsp_only = bool(dsp) and (not models or models == ["dsp-only"])
    inputs = [r.get("effective_input") or {} for r in receipts]
    known = bool(inputs) and all(row.get("status") == "known" for row in inputs)
    rates = {row.get("sample_rate_hz") for row in inputs} if known else set()
    channels = {row.get("channels") for row in inputs} if known else set()
    rate = native_rate if dsp_only else next(iter(rates)) if len(rates) == 1 else None
    count = (
        native_channels
        if dsp_only
        else next(iter(channels))
        if len(channels) == 1
        else None
    )
    notes = []
    if native_rate or native_channels:
        notes.append(
            f"Native source: {native_rate or 'unknown'} Hz, {native_channels or 'unknown'} channel(s)."
        )
    blind = ["Absolute physical level and capture bandwidth are unverified."]
    sources = ["oida DSP feature block (deterministic measurement)"] if dsp else []
    if not dsp_only:
        sources.extend(
            dict.fromkeys(
                f"{row['provider']} adapter ({row.get('model_kind', 'unspecified')})"
                for row in receipts
                if row.get("provider")
            )
        )
        # Pre-receipt MOSS reports named the model but did not measure the
        # input array. Keep only the legacy label, without inferring its rate.
        if not receipts and any("moss-audio" in model.lower() for model in models):
            for key in ("caption", "events", "transcript", "speech", "music"):
                value = report.get(key)
                if (
                    isinstance(value, dict)
                    and (
                        value.get("present") or value.get("dense") or value.get("brief")
                    )
                ) or (isinstance(value, list) and value):
                    sources.append(f"MOSS-Audio {key} pass")
        if not rate or not count:
            blind.append(
                "Model preprocessing is unobserved or differs between passes. Consult the individual receipts."
            )
        if count == 1:
            blind.append("A mono model input cannot establish stereo position.")
        blind.append(
            "Model observations are attributable inferences. Measured claims require independent measurements."
        )
    return {
        "substrate": "dsp_toolchain"
        if dsp_only
        else "hybrid_agent_stack"
        if models
        else "unknown",
        "perception_sources": sources,
        "sample_rate_hz": rate,
        "channels": count,
        "bandwidth_limit_hz": rate / 2
        if isinstance(rate, (int, float)) and rate > 0
        else None,
        "known_blind_spots": blind,
        "capture_notes": notes,
        "model_ids": models,
    }


def build_listening_output(
    object_listened_to: str,
    mode: str,
    claims: dict[str, list[dict[str, str]]],
    *,
    recommended_next_mode: str = "undetermined",
    report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    apparatus = build_apparatus(report)
    sources = (
        ", ".join(str(source) for source in apparatus.get("perception_sources", [])[:2])
        or "machine perception"
    )
    risks = empty_risks()
    risks["hallucination"].append(
        "Audio models can overstate acoustic evidence; retain time anchors and uncertainty notes."
    )
    risks["over_identification"].append(
        "Source, speaker identity, age, accent, and emotion claims require caution."
    )
    mediations = empty_mediations()
    mediations["technical"].append(f"Declared perception apparatus: {sources}.")
    mediations["computational"].append(
        "PerceptionReport evidence is model output plus any declared measurements, not direct human listening."
    )
    return {
        "object_listened_to": object_listened_to,
        "input_type": "model_output",
        "listening_mode": mode,
        "akouo_version": AKOUO_OUTPUT_VERSION,
        "apparatus": apparatus,
        "listener": {"type": "agent", "process": "agent_automated"},
        "listening_context": listening_context_for_report(
            report or {}, apparatus=apparatus
        ),
        "listening_claims": claims,
        "what_appears": summarize_visible_claims(claims),
        "what_remains_hidden": [
            claim["statement"] for claim in claims.get("undetermined", [])[:8]
        ],
        "mediations": mediations,
        "risks": risks,
        "main_reading": f"{mode} reads the PerceptionReport under AKOUO claim permissions.",
        "alternative_reading": "A stricter reading should down-rank any uncorroborated model caption or paralinguistic claim.",
        "recommended_next_mode": recommended_next_mode,
    }


def build_command_output(
    report: dict[str, Any],
    command: str = "/listen",
    question: str | None = None,
    *,
    mode: str | None = None,
    planned: dict[str, Any] | None = None,
) -> dict[str, Any]:
    source = report.get("source") if isinstance(report.get("source"), dict) else {}
    object_listened_to = str(source.get("path") or "audio file")
    evidence_level = evidence_level_for_report(report)
    plan = routing_plan(
        object_listened_to,
        command=command,
        evidence_level=evidence_level,
        prompt=question or "",
        mode=mode,
    )
    if planned is not None:
        # Keep the pre-dispatch chain. Compute permissions only from the final
        # redacted report, even if the adapter or a specialist failed.
        plan["mode_chain"] = planned["mode_chain"]
        plan["route_confidence"] = planned["route_confidence"]
    modes = [entry["mode"] for entry in plan["mode_chain"]]
    claims = _owner_claims(
        map_report_to_claims(
            report, claim_permissions=plan["claim_permissions"], question=question
        )
    )
    route = route_for_command(command)
    outputs = [
        build_listening_output(
            object_listened_to,
            mode,
            claims,
            recommended_next_mode=route.recommended_next_mode,
            report=report,
        )
        for mode in modes
    ]
    skills_called = _skills_called_for_command(command, modes)
    return {
        "command": command,
        "object_listened_to": object_listened_to,
        "input_type": "model_output" if report.get("host") else "audio_file",
        "akouo_version": AKOUO_OUTPUT_VERSION,
        "skills_called": skills_called,
        "execution_order": skills_called,
        "routing_plan": plan,
        "outputs": outputs,
        "synthesis": synthesize_claims(claims, command),
        "claim_summary": claims,
        "risks": [
            "Model captions and paralinguistics are attributable inferences or interpretations, not embodied hearings or measurements.",
            "Contradictions between declared measurements and model perception remain undetermined.",
        ],
        "recommended_next_mode": route.recommended_next_mode,
    }


def build_harness_output(
    report: dict[str, Any],
    command: str = "/listen",
    mode: str | None = None,
    question: str | None = None,
    *,
    planned: dict[str, Any] | None = None,
) -> dict[str, Any]:
    output = build_command_output(
        report, command=command, question=question, mode=mode, planned=planned
    )
    if mode and mode != "route":
        output["synthesis"] = f"{mode} selected from {command}; " + output["synthesis"]
    return output


def _skills_called_for_command(command: str, modes: list[str]) -> list[str]:
    skills = ["akouo-router", *modes]
    if command in {"/reference", "/method", "/study"}:
        skills.append("reference-layer")
    return _dedupe(skills)


def _dedupe(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def summarize_visible_claims(claims: dict[str, list[dict[str, str]]]) -> list[str]:
    visible: list[str] = []
    for category in ("heard", "measured", "inferred", "interpreted"):
        visible.extend(claim["statement"] for claim in claims.get(category, [])[:3])
    return visible[:10] or ["No positive perception claims were available."]


def synthesize_claims(claims: dict[str, list[dict[str, str]]], command: str) -> str:
    counts = {category: len(items) for category, items in claims.items()}
    return (
        f"{command} produced an AKOUO-disciplined listening result with "
        f"{counts.get('heard', 0)} heard, {counts.get('measured', 0)} measured, "
        f"{counts.get('inferred', 0)} inferred, {counts.get('interpreted', 0)} interpreted, "
        f"{counts.get('speculative', 0)} speculative, and {counts.get('undetermined', 0)} undetermined claims."
    )
