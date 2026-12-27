"""Small dashboard replies; complete listening and Auditum stay with their owners."""

import hashlib
import json

MAX_SUMMARY_BYTES = 128 * 1024
MAX_FIELD_BYTES = 12 * 1024


def encoded(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()


def bounded_field(value):
    payload = encoded(value)
    if len(payload) <= MAX_FIELD_BYTES:
        return value
    if isinstance(value, dict):
        return {key: bounded_field(item) for key, item in value.items()}
    return {
        "representation": "omitted_from_reply",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "bytes": len(payload),
    }


def result_page(value, *, offset=0, limit=4096, expected_sha256=None):
    """Bounded JSON text pages of the permission-rechecked current projection."""
    payload = encoded(value)
    if len(payload) > 16 * 1024**2:
        raise ValueError("Retained result exceeds expansion bounds")
    sha = hashlib.sha256(payload).hexdigest()
    if expected_sha256 is not None and sha != expected_sha256:
        raise ValueError(
            "Retained result or disclosure policy changed; start a new expansion"
        )
    text = payload.decode()
    if not 0 <= offset <= len(text) or not 1 <= limit <= 4096:
        raise ValueError("Invalid result page")
    end = min(offset + limit, len(text))
    return dict(
        contract="oida/result-page/v1",
        sha256=sha,
        offset=offset,
        next_offset=end,
        has_more=end < len(text),
        encoding="utf-8-json-text",
        text=text[offset:end],
    )


def _reading(event):
    aggregate = event.get("aggregate") or {}
    if isinstance(aggregate, str):
        return aggregate[:2048]
    if not isinstance(aggregate, dict):
        aggregate = {}
    candidates = [
        aggregate.get(k) for k in ("short_summary", "detailed_summary", "title")
    ]
    candidates.extend(
        route.get("summary")
        for route in (event.get("routes") or [])
        if isinstance(route, dict)
    )
    return next((v[:2048] for v in candidates if isinstance(v, str) and v.strip()), "")


def _inline(event):
    # A reference alone is useless for intentionally unretained results.
    value = {
        k: event[k]
        for k in (
            "id",
            "created_at",
            "privacy_mode",
            "raw_audio_policy",
            "listening_identity",
            "listening_plan",
            "duration_ms",
        )
        if k in event and len(encoded(event[k])) <= MAX_FIELD_BYTES
    }
    value.update(
        representation="bounded_excerpt",
        reading=event.get("reading") or _reading(event),
        omitted=True,
    )
    value["aggregate"] = {"short_summary": value["reading"]}
    value["pass_provenance"] = [
        {
            k: row[k]
            for k in (
                "model",
                "model_id",
                "provider_id",
                "role",
                "status",
                "actual_audio_model",
                "requested_audio_model",
            )
            if k in row and len(encoded(row[k])) <= 768
        }
        for row in (event.get("pass_provenance") or [])[:8]
        if isinstance(row, dict)
    ]
    return value


def compact_listening_result(
    event, *, remembered=None, remember_requested=False, retrievable=False
):
    summary = {
        key: bounded_field(event[key])
        for key in (
            "id",
            "created_at",
            "captured_at",
            "duration_ms",
            "location",
            "source",
            "segment",
            "aggregate",
            "privacy_mode",
            "raw_audio_policy",
            "listening_plan",
            "listening_identity",
            "route_decisions",
            "audio_route",
            "apparatus",
            "acoustics",
            "pass_provenance",
            "listening_task_status",
            "capture",
            "covenant",
        )
        if key in event
    }
    summary["representation"] = "summary"
    summary["reading"] = _reading(event)
    if len(encoded(event.get("pass_provenance", []))) > MAX_FIELD_BYTES:
        summary["pass_provenance"] = _inline(event)["pass_provenance"]
    if "specialist_evidence" in event:
        # Keep the lane-level results. Duplicated frames, deployment manifests
        # and resource probes belong to the full, policy-rechecked projection.
        summary["specialist_evidence"] = [
            bounded_field(
                {
                    key: value
                    for key, value in lane.items()
                    if key not in {"frame", "deployment_manifest", "measurement"}
                }
            )
            for lane in event["specialist_evidence"]
            if isinstance(lane, dict)
        ]
    summary["routes"] = [
        {
            key: bounded_field(route[key])
            for key in ("route_id", "route_name", "summary")
            if key in route
        }
        for route in (event.get("routes") or [])[:16] if isinstance(route, dict)
    ]
    # Never include session/background/history siblings in an action acknowledgement.
    saved = remembered or {}
    record_id = saved.get("akousma_id")
    result = dict(
        contract="oida/gateway/v0.6",
        response_mode="summary",
        status="complete",
        outcome="listened",
        listening_event=summary,
        akousma_id=record_id,
        trace_id=(saved.get("trace") or {}).get("id"),
        shared_error=saved.get("shared_error"),
        memory_status="saved"
        if record_id
        else (
            "failed"
            if saved.get("shared_error")
            else "withheld"
            if remember_requested
            else "not_requested"
        ),
    )

    if retrievable and event.get("privacy_mode") != "incognito":
        result["result_reference"] = dict(
            event_id=event.get("id"),
            trace_id=result["trace_id"],
            event_url="/listening/results/" + str(event.get("id") or ""),
            retention="owner-rechecked",
        )
    if len(encoded(result)) > MAX_SUMMARY_BYTES:
        result["listening_event"] = _inline(event)
    return bounded_acknowledgement(result)


def bounded_acknowledgement(result):
    """Enforce the wire budget after optional timing/retention envelopes are added."""
    if len(encoded(result)) <= MAX_SUMMARY_BYTES:
        return result
    value = dict(result)
    for key in ("timings", "library_audio"):
        if key in value:
            payload = encoded(value[key])
            value[key] = dict(
                representation="omitted_from_reply",
                sha256=hashlib.sha256(payload).hexdigest(),
                bytes=len(payload),
            )
    if len(encoded(value)) > MAX_SUMMARY_BYTES:
        event = value.get("listening_event") or {}
        value["listening_event"] = _inline(event)
    if len(encoded(value)) > MAX_SUMMARY_BYTES:
        raise ValueError("Action envelope exceeds its declared response budget")
    return value
