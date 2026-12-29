"""Provider-neutral Oída gateway contract.

The gateway has two perception paths:

* Oída-owned perception, where an engine such as MOSS-Audio receives the audio.
* Host perception, where an audio-capable agent supplies structured observations
  and Oída contributes routing, epistemic discipline, provenance, and memory.

The second path deliberately does not pretend that every host model has the
same acoustic apparatus.  Its declared apparatus travels with every listening
event and controls which claims can be treated as supported.
"""
from __future__ import annotations

from typing import Any

from harness.akouo.command import build_harness_output
from oida.retention import may_retain
from oida.accountable import listening_context_for_report, refusal_outcome
from oida.akouo_skills import akouo_manifest, route_preset
from oida.contracts import (
    AUDITUM_PROJECTIONS,
    AudioDataRef,
    AudioSegment,
    AudioSourceDescriptor,
    PrivacyMode,
    RawAudioPolicy,
    new_id,
    now_iso,
)
from oida import __version__
from oida.listening import listening_event_dict
from oida.listening_identity import (
    LISTENING_IDENTITY_CONTRACT,
    LISTENING_IDENTITY_FILENAME,
    LISTENING_IDENTITY_ROLE,
    ListeningIdentitySnapshot,
)
from oida.memory import earworm_context_for_event

GATEWAY_CONTRACT = "oida/gateway/v0.6"
HOST_PERCEPTION_CONTRACT = "oida/host-perception/v0.4"
SUPPORTED_HOSTS = ("hermes", "codex", "claude", "openclaw", "opencode", "generic")
CLAIM_CATEGORIES = ("heard", "measured", "inferred", "interpreted", "speculative", "undetermined")


def _auditum_capability() -> dict[str, Any]:
    try:
        import auditum

        return {
            "spec_version": "v1.0-draft3",
            "package_version": auditum.__version__,
            "media_type": "application/vnd.auditum+zip",
            "projections": list(AUDITUM_PROJECTIONS),
            "default_projection": "redacted",
            "policy_schema": auditum.POLICY_SCHEMA,
            "reconstructability_gate": True,
            "endpoints": {
                "export": "/akousmata/auditum/export",
                "import": "/akousmata/auditum/import",
                "list": "/akousmata/auditum",
                "inspect": "/akousmata/auditum/{genesis_id}",
                "media": "/akousmata/auditum/{genesis_id}/media/{media_id}",
                "similar": "/akousmata/auditum/{genesis_id}/similar",
                "exchange_capabilities": "/owner/exchange/capabilities",
                "exchange_offer": "/owner/exchange/auditum-offer",
                "exchange_receive": "/owner/exchange/auditum-receive",
            },
        }
    except ImportError:
        return {"available": False}


def gateway_manifest(*, version: str | None = None) -> dict[str, Any]:
    """Describe the stable surface agents should integrate against."""
    version = version or __version__
    akouo = akouo_manifest()
    auditum_cap = _auditum_capability()
    return {
        "name": "oida",
        "display_name": "oída",
        "evidence_limits": {
            "native_beyond_band_understanding": "not_established",
            "inter_agent_negotiation": "record_exchange_only",
            "promotion_requires": "configuration-specific apparatus, effective model input and evaluated task evidence",
        },
        "version": version,
        "contract": GATEWAY_CONTRACT,
        "role": ["listening_agent", "agentic_listening_harness", "local_gateway"],
        "components": {
            "akouo": {
                "role": "listening router and claim discipline",
                "contract": f"akouo/{akouo['akouo_contract_version']}",
                "host_profile_version": akouo["version"],
            },
            "earworm": {"role": "auditum, event, provenance, and context protocol", "contract": "earworm/v0.7", "akousma_schema": "1.6"},
            "akousmata": {"role": "local accountable-memory store and navigator", "contract": "akousmata/v0.7"},
            "auditum": {
                "role": "portable provenance archive",
                "spec_version": auditum_cap.get("spec_version", "v1.0-draft3"),
                "media_type": auditum_cap.get("media_type", "application/vnd.auditum+zip"),
                **({"package_version": auditum_cap["package_version"]} if "package_version" in auditum_cap else {}),
            },
        },
        "auditum": auditum_cap,
        "perception_paths": {
            "oida_owned": {
                "description": "Oída reads a local audio source with its configured engine and DSP.",
                "local_engines": ["moss_audio", "stub_dsp", "openai_compatible_local"],
            },
            "host_supplied": {
                "description": "An audio-capable host submits structured perception; Oída routes, audits, traces, and remembers it.",
                "contract": HOST_PERCEPTION_CONTRACT,
                "supported_hosts": list(SUPPORTED_HOSTS),
            },
        },
        "listening_identity": {
            "contract": LISTENING_IDENTITY_CONTRACT,
            "filename": LISTENING_IDENTITY_FILENAME,
            "role": LISTENING_IDENTITY_ROLE,
            "empty_by_default": True,
            "event_content_included": False,
            "host_declaration_contract": HOST_PERCEPTION_CONTRACT,
        },
        "transports": {
            "rest": "/gateway/*",
            "mcp_stdio": "oida gateway --stdio --ensure-daemon",
            "dashboard": "/",
            "library": "/library/",
            "remote_ear": "/remote",
            "listening_identity": "/listening",
            "covenant": "/covenant",
        },
        "schemas": {
            "host_perception": "/gateway/schema/host-perception",
            "listening_event": "/gateway/schema/listening-event",
            "listening_context": "/gateway/schema/listening-context",
            "route_outcome": "/gateway/schema/route-outcome",
        },
        "privacy": {
            "local_first": True,
            "memory_is_explicit": True,
            "raw_audio_default": "external_ref",
            "remote_access": "operator-configured private network only",
        },
        "memory_accounts": {
            "separate_human_and_machine_records": True,
            "machine_core_immutable": True,
            "human_revisions": "additive_new_record",
            "classification_source": "auditum.listenings[].listener_type",
            "notes_imply_heard": False,
            "library": "/library/",
        },
        "route_presets": [preset["id"] for preset in akouo["route_presets"]],
        "optional_components": {
            "germ": _germ_capability(),
        },
    }


def _germ_capability() -> dict[str, Any]:
    try:
        from oida.akousma_bridge import germ_capability

        return germ_capability()
    except ImportError:
        return {
            "optional": True,
            "configured": False,
            "enabled": False,
            "base_url": None,
            "reachable": None,
            "modes": [],
            "handoff_requires_explicit_action": True,
            "reason": "The optional akousma bridge is not installed.",
        }


def decision_first_refusal(
    *,
    perception_path: str,
    source_type: str,
    refusal: str,
    covenant_engine: Any,
    remember: bool,
    gate: str = "input",
    refusal_category: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Complete and optionally retain a refusal without inventing perception."""

    subject = f"{source_type.replace('_', ' ')} listening input"
    covenant = covenant_engine.event_block(
        rules_applied=[str(refusal)],
        withheld=[{"rule": str(refusal), "subject": subject, "count": 1}],
    )
    outcome = refusal_outcome(
        perception_path=perception_path,
        subject=subject,
        reason=(
            f"The adopted covenant {covenant_engine.covenant.id} refused this input before listening: "
            f"{refusal}"
        ),
        gate=gate,
        covenant=covenant,
        remember_requested=remember,
    )
    if refusal_category:
        # Keep the wire schema and the persisted decision receipt identical.
        unavailable = refusal_category == "detector_unavailable"
        outcome["receipt"].update(
            result=refusal_category,
            recovery="Restore local speech screening and submit a new bounded WAV."
            if unavailable else "Submit a new speech-free excerpt.",
        )
        outcome["honest_absences"][0].update(
            kind="unavailable" if unavailable else "withheld",
            note="Local screening could not clear the input. No speech finding was made."
            if unavailable else "Local screening indicated speech. The input was withheld.",
        )
    memory_refusal = covenant_engine.forbids_retention("memory")
    if remember and memory_refusal:
        outcome["memory"] = {
            "requested": True,
            "status": "withheld",
            "akousma_id": None,
            "reason": str(memory_refusal),
        }
        outcome["honest_absences"].append({
            "kind": "withheld",
            "subject": "decision-record retention",
            "attributed_to": str(covenant_engine.covenant.id),
            "count": 1,
            "note": "The refusal was returned to the caller but not written to durable memory.",
        })

    from oida.akousma_bridge import build_decision_akousma, persist_akousma

    provenance_type = {
        "file": "imported",
        "external_stream": "imported",
        "generated": "generated",
    }.get(source_type, "recorded" if source_type in {"live_input", "system_output", "buffer"} else "unknown")
    origin = {
        "live_input": "live-input",
        "buffer": "live-input",
        "system_output": "system-output",
        "external_stream": "system-output",
        "generated": "generated",
    }.get(source_type, "file")
    record = build_decision_akousma(
        outcome,
        source_type=provenance_type,
        origin=origin,
        session_id=session_id,
    )
    if remember and not memory_refusal:
        try:
            akousma_id = persist_akousma(record)
            outcome["memory"] = {
                "requested": True,
                "status": "retained",
                "akousma_id": akousma_id,
            }
        except (OSError, RuntimeError, ValueError):
            outcome["memory"] = {
                "requested": True,
                "status": "unavailable",
                "akousma_id": None,
                "reason": "The shared accountable-memory store was unavailable; the refusal remains in this response.",
            }
    return {
        "contract": GATEWAY_CONTRACT,
        "perception_path": perception_path,
        "status": "complete",
        "outcome": "refused",
        **({"refusal_category": refusal_category} if refusal_category else {}),
        "route_outcome": outcome,
        "decision_record": record,
        "listening_event": None,
        "perception_report": None,
        "command_output": None,
        "earworm": {
            "protocol": "earworm",
            "version": "0.7.0",
            "auditum": record["auditum"],
        },
        "trace": None,
    }


def normalize_host_perception(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize a host report into the report vocabulary consumed by AKOÚŌ.

    Host observations remain visible in ``host_observations``; derived caption,
    transcript, event, speech, and music blocks merely make existing Oída
    surfaces useful without erasing the original report.
    """
    host = _dict(payload.get("host"))
    host_id = str(host.get("id") or "generic").strip().lower()
    if host_id not in SUPPORTED_HOSTS:
        host_id = "generic"
    model = str(host.get("model") or host.get("model_id") or "host-audio-model")
    source = _dict(payload.get("source"))
    apparatus = _normalize_apparatus(_dict(payload.get("apparatus")), host_id=host_id, model=model)
    observations = _normalize_observations(payload.get("observations"), model=model)
    measurements = _dict(payload.get("measurements"))
    dsp = _dsp_block(measurements, source, apparatus)
    transcript = _transcript_block(payload.get("transcript"))
    events = _events_block(payload.get("events"))
    speech = _speech_block(payload.get("speech"))
    caption = _caption_block(
        payload.get("caption"),
        observations,
        transcript_present=bool(transcript.get("present")),
        speech_present=bool(speech.get("present")),
    )
    music = _music_block(payload.get("music"))
    uncertainty = _string_list(payload.get("uncertainty"))
    uncertainty.extend(_string_list(apparatus.get("known_blind_spots")))
    source_uri = str(source.get("uri") or source.get("path") or f"host://{host_id}/{host.get('session_id') or 'session'}")
    normalized = {
        "version": "0.4",
        "contract": HOST_PERCEPTION_CONTRACT,
        "source": {
            "path": source_uri,
            "label": str(source.get("label") or "Host-provided audio"),
            "type": str(source.get("type") or "external_stream"),
            "duration_s": _number(source.get("duration_s") or measurements.get("duration_s")),
            "sr_native": _integer(source.get("sample_rate") or apparatus.get("sample_rate_hz")),
            "channels": _integer(source.get("channels") or apparatus.get("channels")),
            "sha256": source.get("sha256"),
            "audio_available_to_oida": bool(source.get("audio_available_to_oida", False)),
        },
        "engine": {
            "daemon": host_id,
            "model": model,
            "profile": "host-supplied",
            "params": {},
            "thinking_budget": host.get("thinking_budget"),
            "chunks": [],
            "wall_ms": host.get("wall_ms"),
            "unavailable_reason": None,
        },
        "host": {
            "id": host_id,
            "session_id": host.get("session_id"),
            "model": model,
            "provider": host.get("provider"),
            "audio_input_capable": bool(host.get("audio_input_capable", True)),
        },
        "listening_identity": _dict(payload.get("listening_identity")) or None,
        # Host declarations are retained as attributed input. The gateway
        # computes the effective context below and never accepts a host's
        # capability declaration as operational authority.
        "host_declared_listening_context": _dict(payload.get("listening_context")) or None,
        "apparatus": apparatus,
        "host_observations": observations,
        "dsp": dsp,
        "transcript": transcript,
        "events": events,
        "caption": caption,
        "speech": speech,
        "music": music,
        "qa": {"question": None, "answer": "", "answer_segments": [], "confidence": "undetermined", "notes": []},
        "model_uncertainty_notes": _dedupe(uncertainty),
        "forbidden_topics_triggered": [],
        "raw_host_report": payload.get("raw_report"),
    }
    normalized["listening_context"] = listening_context_for_report(
        normalized,
        apparatus=apparatus,
        raw_audio_policy="not_stored",
        privacy_mode="session",
        action_mode="observe_only",
    )
    context = normalized["listening_context"]
    human_listener_ids = {
        str(participant.get("id"))
        for participant in context.get("participants", [])
        if isinstance(participant, dict)
        and participant.get("type") == "human"
        and participant.get("standing") == "listener"
    }
    attributable_human_passes = {
        str(listening_pass.get("id"))
        for listening_pass in context.get("listening_passes", [])
        if isinstance(listening_pass, dict)
        and str(listening_pass.get("listener_id") or "") in human_listener_ids
    }
    for observation in observations:
        if (
            observation.get("category") == "heard"
            and observation.get("listening_pass_id") not in attributable_human_passes
        ):
            observation["category"] = "inferred"
            observation["basis"] = (
                f"{observation.get('basis')}; demoted because the declared pass does not resolve "
                "to a human listener participant"
            )
    return normalized


def harness_host_perception(
    payload: dict[str, Any],
    *,
    route_preset_id: str = "basic",
    command: str | None = None,
    question: str | None = None,
    remember: bool = False,
    memory: Any | None = None,
    privacy_mode: PrivacyMode = "session",
    raw_audio_policy: RawAudioPolicy = "not_stored",
    enabled_skill_ids: list[str] | None = None,
    disabled_skill_ids: list[str] | None = None,
    covenant_engine: Any | None = None,
    listening_identity_snapshot: ListeningIdentitySnapshot | None = None,
) -> dict[str, Any]:
    """Run host perception through the complete listening harness."""
    preset = route_preset(route_preset_id)
    rules_applied: list[str] = []
    withheld: list[dict[str, Any]] = []
    if covenant_engine is not None:
        source = _dict(payload.get("source"))
        source_type = str(source.get("type") or "external_stream")
        refusal = covenant_engine.refuse_source(source_type) or covenant_engine.refuse_quiet_hours()
        if refusal:
            host = _dict(payload.get("host"))
            return decision_first_refusal(
                perception_path="host_supplied",
                source_type=source_type,
                refusal=str(refusal),
                covenant_engine=covenant_engine,
                remember=remember and may_retain(privacy_mode, covenant_engine),
                session_id=str(host.get("session_id") or "") or None,
            )
        if covenant_engine.forbids_retention("raw-audio"):
            raw_audio_policy = "not_stored"
            rules_applied.append("do_not_retain:raw-audio")
    perception = normalize_host_perception(payload)
    if covenant_engine is not None:
        perception, perception_withheld = covenant_engine.redact_perception(perception)
        withheld.extend(perception_withheld)
    command_output = build_harness_output(perception, command=command or preset.akouo_command, question=question)
    if covenant_engine is not None:
        command_output, command_withheld = covenant_engine.redact_command_output(command_output)
        withheld.extend(command_withheld)
    segment = _host_segment(perception, privacy_mode=privacy_mode, raw_audio_policy=raw_audio_policy)
    identity_snapshot = listening_identity_snapshot or ListeningIdentitySnapshot.empty()
    identity_block = identity_snapshot.host_event_block(payload.get("listening_identity"))
    event = listening_event_dict(
        perception,
        command_output=command_output,
        segment=segment,
        route_preset_id=preset.id,
        enabled_skill_ids=enabled_skill_ids,
        disabled_skill_ids=disabled_skill_ids,
        privacy_mode=privacy_mode,
        raw_audio_policy=raw_audio_policy,
        listening_identity=identity_block,
        # Compared against event labels so the orientation cannot become the
        # account's title. It is not stored: the event carries identity_block,
        # which is a digest and an application state, never the document.
        identity_text=identity_snapshot.text,
    )
    if identity_block.get("application") == "revision_mismatch":
        event.setdefault("aggregate", {}).setdefault("warnings", []).append(
            "The host declared a different LISTENING.md revision; identity application is not attributed."
        )
    if covenant_engine is not None:
        event["covenant"] = covenant_engine.event_block(
            rules_applied=rules_applied,
            withheld=withheld,
        )
    trace = None
    if memory is not None:
        event = memory.enrich_event(event)
        memory_refusal = covenant_engine.forbids_retention("memory") if covenant_engine is not None else None
        if memory_refusal:
            rules_applied.append("do_not_retain:memory")
            event["covenant"] = covenant_engine.event_block(
                rules_applied=rules_applied,
                withheld=withheld,
            )
        if remember and privacy_mode != "incognito" and not memory_refusal:
            host_id = str(perception.get("host", {}).get("id") or "generic")
            trace = memory.remember(event, tags=["host-perception", f"host-{host_id}"])
            event.setdefault("memory", {})["saved_trace_id"] = trace["id"]
    earworm = trace.get("earworm") if isinstance(trace, dict) else earworm_context_for_event(event)
    return {
        "contract": GATEWAY_CONTRACT,
        "perception_path": "host_supplied",
        "status": "complete",
        "outcome": "listened",
        "listening_event": event,
        "perception_report": perception,
        "command_output": command_output,
        "earworm": earworm,
        "trace": trace,
    }


def _host_segment(
    report: dict[str, Any], *, privacy_mode: PrivacyMode, raw_audio_policy: RawAudioPolicy
) -> AudioSegment:
    source = _dict(report.get("source"))
    host = _dict(report.get("host"))
    apparatus = _dict(report.get("apparatus"))
    source_type = str(source.get("type") or "external_stream")
    if source_type not in {"live_input", "system_output", "file", "buffer", "generated", "external_stream"}:
        source_type = "external_stream"
    uri = str(source.get("path") or "")
    keep_ref = raw_audio_policy in {"saved", "external_ref"} and bool(source.get("audio_available_to_oida"))
    data_ref = AudioDataRef(
        kind="external" if keep_ref else "none",
        uri=uri if keep_ref else None,
        sha256=str(source.get("sha256")) if source.get("sha256") else None,
    )
    descriptor = AudioSourceDescriptor(
        type=source_type,  # type: ignore[arg-type]
        label=str(source.get("label") or "Host-provided audio"),
        platform=str(host.get("id") or "generic"),
        details={
            "host": host,
            "apparatus": apparatus,
            "audio_available_to_oida": bool(source.get("audio_available_to_oida")),
        },
    )
    return AudioSegment(
        id=new_id("seg"),
        source=descriptor,
        created_at=now_iso(),
        duration_ms=round(float(source.get("duration_s") or 0) * 1000),
        sample_rate=int(source.get("sr_native") or apparatus.get("sample_rate_hz") or 0),
        channels=int(source.get("channels") or apparatus.get("channels") or 0),
        format="other",
        data_ref=data_ref,
        ephemeral=raw_audio_policy in {"not_stored", "temp"},
        user_initiated=True,
        privacy_mode=privacy_mode,
        metadata={
            "contract": HOST_PERCEPTION_CONTRACT,
            "perception_path": "host_supplied",
            "raw_audio_policy": raw_audio_policy,
        },
    )


def _normalize_apparatus(value: dict[str, Any], *, host_id: str, model: str) -> dict[str, Any]:
    sources = _string_list(value.get("perception_sources")) or [f"{host_id} audio-input model ({model})"]
    blind_spots = _string_list(value.get("known_blind_spots"))
    if not blind_spots:
        blind_spots = [
            "The host did not declare its acoustic preprocessing, bandwidth, channel reduction, or calibration.",
            "Host-model perceptions are attributable inferences, not embodied hearings or signal measurements.",
        ]
    return {
        "substrate": str(value.get("substrate") or "host_audio_model"),
        "perception_sources": sources,
        "model_ids": _string_list(value.get("model_ids")) or [model],
        "sample_rate_hz": _integer(value.get("sample_rate_hz")),
        "channels": _integer(value.get("channels")),
        "bandwidth_limit_hz": _integer(value.get("bandwidth_limit_hz")),
        "absolute_level_calibrated": bool(value.get("absolute_level_calibrated", False)),
        "known_blind_spots": blind_spots,
    }


def _normalize_observations(value: Any, *, model: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, str):
            item = {"statement": item}
        if not isinstance(item, dict) or not str(item.get("statement") or "").strip():
            continue
        category = str(item.get("category") or "inferred")
        if category not in CLAIM_CATEGORIES:
            category = "undetermined"
        source = str(item.get("source") or "model")
        if source not in {"audio", "dsp", "metadata", "model", "transcript", "context", "memory", "human"}:
            source = "model"
        basis = str(item.get("basis") or f"{model} host audio perception")
        listening_pass_id = (
            item["listening_pass_id"].strip()
            if isinstance(item.get("listening_pass_id"), str) and item["listening_pass_id"].strip()
            else None
        )
        if category == "heard" and (source != "human" or not listening_pass_id):
            category = "inferred"
            basis = f"{basis}; demoted because heard requires an attributable embodied listening pass"
        result.append(
            {
                "statement": " ".join(str(item["statement"]).split()),
                "category": category,
                "confidence": str(item.get("confidence") or "medium"),
                "basis": basis,
                "source": source,
                "speech_content": bool(item.get("speech_content")) or source == "transcript",
                "time_range": item.get("time_range") if isinstance(item.get("time_range"), dict) else None,
                "listening_pass_id": listening_pass_id,
            }
        )
    return result


def _dsp_block(measurements: dict[str, Any], source: dict[str, Any], apparatus: dict[str, Any]) -> dict[str, Any]:
    features = _dict(measurements.get("features"))
    for key, value in measurements.items():
        if key not in {"features", "duration_s", "sample_rate", "channels"} and isinstance(value, (int, float)):
            features[key] = value
    return {
        "durationSeconds": _number(measurements.get("duration_s") or source.get("duration_s")),
        "sampleRate": _integer(measurements.get("sample_rate") or source.get("sample_rate") or apparatus.get("sample_rate_hz")),
        "channelCount": _integer(measurements.get("channels") or source.get("channels") or apparatus.get("channels")),
        "features": features,
        "measurement_source": str(measurements.get("source") or "host_declared"),
    }


def _transcript_block(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        return {"present": bool(value.strip()), "language": None, "segments": [{"t0": None, "t1": None, "text": value.strip(), "confidence": "medium"}], "notes": []}
    block = _dict(value)
    segments = block.get("segments") if isinstance(block.get("segments"), list) else []
    return {
        "present": bool(block.get("present", segments)),
        "language": block.get("language"),
        "segments": segments,
        "notes": _string_list(block.get("notes")),
    }


def _events_block(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result = []
    for item in value:
        if isinstance(item, str):
            item = {"label": item}
        if not isinstance(item, dict) or not item.get("label"):
            continue
        result.append(
            {
                "t0": _number(item.get("t0")),
                "t1": _number(item.get("t1")),
                "label": str(item["label"]),
                "description": str(item.get("description") or ""),
                "corroborated_by_dsp": bool(item.get("corroborated_by_dsp", False)),
                "confidence": str(item.get("confidence") or "medium"),
            }
        )
    return result


def _caption_block(
    value: Any,
    observations: list[dict[str, Any]],
    *,
    transcript_present: bool = False,
    speech_present: bool = False,
) -> dict[str, Any]:
    if isinstance(value, str):
        return {
            "dense": value.strip() or None,
            "brief": value.strip() or None,
            "speech_content": bool(value.strip()),
        }
    block = _dict(value)
    fallback_item = next(
        (item for item in observations if item["category"] in {"heard", "inferred"}),
        None,
    )
    fallback = fallback_item.get("statement") if isinstance(fallback_item, dict) else None
    # Caption text is free-form and may contain verbatim speech even when the
    # host omitted a transcript marker. Taint all non-empty caption prose.
    speech_content = bool(
        block.get("dense")
        or block.get("brief")
        or fallback
        or block.get("speech_content")
        or transcript_present
        or speech_present
        or (isinstance(fallback_item, dict) and fallback_item.get("speech_content"))
    )
    return {
        "dense": block.get("dense") or fallback,
        "brief": block.get("brief") or fallback,
        "speech_content": speech_content,
    }


def _speech_block(value: Any) -> dict[str, Any]:
    block = _dict(value)
    dimensions = _dict(block.get("dimensions"))
    return {"present": bool(block.get("present", dimensions)), "dimensions": dimensions, "identity_caution": True, "notes": _string_list(block.get("notes"))}


def _music_block(value: Any) -> dict[str, Any]:
    block = _dict(value)
    return {
        "present": bool(block.get("present", block.get("description"))),
        "description": block.get("description"),
        "tempo_feel": block.get("tempo_feel"),
        "dsp_bpm_candidate": _number(block.get("dsp_bpm_candidate")),
        "moss_bpm_candidate": _number(block.get("model_bpm_candidate") or block.get("moss_bpm_candidate")),
        "notes": _string_list(block.get("notes")),
    }


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _string_list(value: Any) -> list[str]:
    return [str(item).strip() for item in value if str(item).strip()] if isinstance(value, list) else []


def _integer(value: Any) -> int | None:
    return int(value) if isinstance(value, (int, float)) else None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))
