"""Validate temporal syntax, never the acoustic truth of a model's words."""

import math
import re

from oida.specialists.deep_worker import permitted_answer

TASKS = frozenset({"omni_3b", "omni_7b", "audio_flamingo", "music_flamingo"})
CONTRACT = "oida/interval-hypotheses/v1"

# Consume the entire numeric field, including invalid signs and clock components.
# A malformed prefix cannot turn into a valid suffix by restarting at a digit.
_TIME = r"(?:[+−-]\s*)?(?:(?:\d+:){0,2}(?:\d+(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?|nan|inf(?:inity)?)"
_UNIT = r"(?:\s*(?:s(?:ec(?:ond)?s?)?)\b)?"
_RANGE = re.compile(
    rf"(?:from\s+)?(?:(?P<open>[\[(])\s*|(?<![\w.:+−-]))"
    rf"(?P<a>{_TIME}){_UNIT}\s*(?:[-‐‑–—→]|to\b)\s*(?P<b>{_TIME}){_UNIT}"
    r"(?![\w.]|\s*:\d)(?:\s*(?P<close>[\])]))?",
    re.I,
)
_RESIDUE = re.compile(
    r"\d\s*[:‐‑–—→-]\s*[\d.]*|\d\s*(?:s(?:ec(?:ond)?s?)?|minutes?|ms)\b"
    r"|(?:\b(?:from|at|until|between)\s+[\d.]|\d\s+to\s+[\d.])|[\[\]<>]"
    r"|\b(?:nan|inf(?:inity)?)\b|(?:^|\s)[−‐‑–—-]\s*\d|(?:^|\s)\d+(?:\.\d+)?\s*$",
    re.I,
)
_DIALOGUE = re.compile(
    r"(?:^|\s)(?:system|human|user|assistant|question|answer|reasoning|analysis|thoughts?)\s*:",
    re.I,
)
_ABSTAIN = re.compile(
    r"^(?:undetermined|unknown|unclear|unsure|n/?a|cannot tell|no answer)\W*$", re.I
)
_LOOP = re.compile(r"\b(.{4,100}?)(?:[\s,.;!]+?\1){2,}\b", re.I)


def seconds(value):
    value = "".join(value.split())
    parts = value.split(":")
    if len(parts) > 1 and (
        value.startswith(("-", "−"))
        or any(len(x.split(".")[0]) != 2 or not 0 <= float(x) < 60 for x in parts[1:])
    ):
        raise ValueError
    n = 0
    for part in parts:
        n = n * 60 + float(part.replace("−", "-"))
    if not math.isfinite(n):
        raise ValueError
    return n


def safe_caption(text):
    return (
        isinstance(text, str)
        and 0 < len(text) <= 4096
        and text == permitted_answer(text)
        and not _DIALOGUE.search(text)
        and any(c.isalpha() for c in text)
        and not (_ABSTAIN.match(text) or _RESIDUE.search(text) or _LOOP.search(text))
    )


def finite(x):
    return (type(x) is int and x.bit_length() < 1024) or (
        type(x) is float and math.isfinite(x)
    )


def validate_answer(value, duration, origin=0):
    """Return a client-safe lane and the separate permitted owner original."""
    if not (
        finite(duration)
        and duration > 0
        and finite(origin)
        and origin >= 0
        and math.isfinite(origin + duration)
    ):
        raise ValueError("Invalid excerpt clock")
    raw = value["result"]
    rows = []
    end = 0
    for window in raw["windows"]:
        a, b = window["start_seconds"], window["end_seconds"]
        if not (finite(a) and finite(b) and a == end and a < b <= duration):
            raise ValueError("Unverified transport windows")
        rows.append(dict(start_seconds=a, end_seconds=b))
        end = b
    if end != duration:
        raise ValueError("Incomplete transport")
    text = permitted_answer(raw["text"])
    generation = (value.get("measurement") or {}).get("generation") or {}
    stop = generation.get("stop")
    limits = list(value.get("limitations") or [])
    limits.append(
        "Times are relative to the excerpt. Only interval syntax and bounds were checked."
    )
    exclusions, claims, seen = [], [], set()
    repeats = 0

    def exclude(index, reason):
        exclusions.append(dict(index=index, reason=reason))

    if stop and stop != "eos":
        limits.append(
            {
                "loop": "Repeated token sequence stopped generation.",
                "budget": "Token budget reached. The final description may be incomplete.",
            }.get(stop, "Generation ended without an end token.")
        )
    permitted = text
    dialogue = _DIALOGUE.search(text)
    if dialogue:
        text = text[: dialogue.start()].strip()
        exclude(0, "generated_dialogue")
    matches = list(_RANGE.finditer(text)) if len(text) <= 4096 else []
    if raw.get("abstention") == "empty_encoder_window":
        if text:
            raise ValueError("Inconsistent encoder abstention")
        exclude(0, "empty_encoder_window")
        limits.append(
            "The last audio window produces no encoder token. No model description was generated."
        )
    elif not text:
        exclude(0, "no_permitted_answer")
    elif len(text) > 4096:
        exclude(0, "oversize_answer")
    elif not matches:
        exclude(
            0, "abstained" if _ABSTAIN.match(text) else "missing_or_malformed_interval"
        )
    elif text[: matches[0].start()].strip():
        exclude(0, "unanchored_prefix")
    for i, match in enumerate(matches, 1):
        fragment = text[match.end() : matches[i].start() if i < len(matches) else None]
        caption = " ".join(fragment.lstrip(" \t\n:‐‑–—,").split())
        try:
            a, b = seconds(match["a"]), seconds(match["b"])
        except ValueError:
            exclude(i, "malformed_time")
            continue
        if (match["open"], match["close"]) not in [
            (None, None),
            ("[", "]"),
            ("(", ")"),
        ]:
            exclude(i, "malformed_interval")
        elif a < 0 or b > duration:
            exclude(i, "outside_excerpt")
        elif b <= a or origin + a >= origin + b:
            exclude(i, "nonpositive_interval")
        elif claims and a < claims[-1]["end_seconds"]:
            exclude(i, "overlap_or_out_of_order")
        elif not caption or (
            i == len(matches)
            and stop
            and stop != "eos"
            and not caption.endswith((".", "!", "?"))
        ):
            exclude(i, "incomplete_caption")
        elif _ABSTAIN.match(caption):
            exclude(i, "abstained")
        elif _LOOP.search(caption):
            exclude(i, "phrase_loop")
        elif not safe_caption(caption):
            exclude(i, "malformed_or_unresolved_timing")
        else:
            # Identical words at different times can describe real periodicity.
            key = caption.casefold().rstrip(".!?,;")
            repeats += int(key in seen)
            seen.add(key)
            claims.append(
                dict(
                    start_seconds=a,
                    end_seconds=b,
                    source_start_seconds=origin + a,
                    source_end_seconds=origin + b,
                    text=caption,
                )
            )
    if repeats:
        limits.append(f"{repeats} repeated descriptions. Recurrence is unverified.")
    if exclusions:
        limits.append(f"{len(exclusions)} exclusions. See the indexed reasons.")
    covered = math.fsum(c["end_seconds"] - c["start_seconds"] for c in claims)
    if covered < duration:
        limits.append("The model left part or all of the excerpt undescribed.")
    result = dict(
        contract=CONTRACT,
        duration_seconds=duration,
        source_offset_seconds=origin,
        status="hypotheses" if claims else "undetermined",
        hypotheses=claims,
        coverage_windows=rows,
        described_seconds=covered,
        exclusions=exclusions,
        repeated_descriptions=repeats,
        mock=raw["mock"],
        text=render(claims),
    )
    if "visual_sha256" in raw:
        result["visual_sha256"] = raw["visual_sha256"]
    return {**value, "result": result, "limitations": limits}, permitted


def checked_claims(result):
    """Recheck retained rows without interpreting legacy answer strings."""
    if not isinstance(result, dict) or result.get("contract") != CONTRACT:
        return None
    duration = result.get("duration_seconds")
    origin = result.get("source_offset_seconds")
    claims = result.get("hypotheses")
    if not (
        finite(duration)
        and 0 < duration <= 1200
        and finite(origin)
        and origin >= 0
        and isinstance(claims, list)
        and result.get("status") == ("hypotheses" if claims else "undetermined")
    ):
        return None
    last = 0
    for claim in claims:
        if not isinstance(claim, dict):
            return None
        a, b = claim.get("start_seconds"), claim.get("end_seconds")
        if not (
            finite(a)
            and finite(b)
            and last <= a < b <= duration
            and origin + a < origin + b
            and finite(origin + b)
            and claim.get("source_start_seconds") == origin + a
            and claim.get("source_end_seconds") == origin + b
            and safe_caption(claim.get("text"))
        ):
            return None
        last = b
    return claims


def withhold(event, current_policy):
    from oida.reasoning.evidence import covenant_blocks_untyped_prose

    policy = current_policy() if current_policy else None
    return (
        event.get("privacy_mode") == "incognito"
        or covenant_blocks_untyped_prose(event.get("covenant"))
        or bool(
            policy
            and (
                policy.forbids_speech()
                or policy.forbids_retention("memory")
                or any(
                    policy.covenant.rules_for(k)
                    for k in ("ignore", "do_not_reveal", "coarsen")
                )
            )
        )
    )


def disclose(event, current_policy=None, *, private=False):
    """Copy on read. A later restriction must also hide the duplicate frame."""
    if not isinstance(event, dict) or not isinstance(
        event.get("specialist_evidence"), list
    ):
        return event
    lanes = []
    for lane in event["specialist_evidence"]:
        if not isinstance(lane, dict):
            continue
        if not isinstance(lane.get("task"), str):
            continue
        if lane.get("task") in TASKS and (
            lane.get("status") == "complete" or "evidence" in lane or "frame" in lane
        ):
            ev = lane.get("evidence")
            result = ev.get("result") if isinstance(ev, dict) else None
            claims = checked_claims(result)
            frame = lane.get("frame")
            features = frame.get("features") if isinstance(frame, dict) else None
            if (
                private
                or lane.get("status") != "complete"
                or withhold(event, current_policy)
                or claims is None
                or result.get("text") != render(claims)
                or (
                    frame is not None
                    and (
                        not isinstance(features, dict)
                        or features != {lane["task"]: result}
                    )
                )
            ):
                lane = dict(
                    task=lane["task"],
                    status="withheld",
                    reason="Current policy or missing interval validation prevents disclosure",
                )
        lanes.append(lane)
    return {**event, "specialist_evidence": lanes}


def render(claims):
    return "\n".join(
        f"[{c['start_seconds']}-{c['end_seconds']}] {c['text']}" for c in claims
    )
