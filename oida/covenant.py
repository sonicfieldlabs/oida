"""The covenant engine: sonic sovereignty as a runtime layer.

A **listening covenant** is a small, human-written document declaring what
this ear will not listen to, will release after hearing, will not reveal,
will not retain, will blur, or will refuse at certain hours — and why.
``parse_covenant`` turns its easy text into *rules* (the executable subset)
and *commitments* (every line the engine cannot execute, carried verbatim).
The covenant is a bridge language, not a guarantee of obedience: it makes
the machine answerable, because what was asked, what was enforced, and what
was withheld are all on the record.

``CovenantEngine`` applies rules at four gates:

- **input** — refuse sources (``do not listen``), honor ``quiet hours``,
  cap ``max window`` and optionally ``require speech-free audio`` before listening.
  The latter requires local voice activity detection (speech-privacy extra)
  and refuses the entire input if detection is unavailable or positive;
- **content** — release ignored classes (``ignore: speech``, ``ignore:
  music``) after triage: their perception passes are never run, and any
  trace of them in the report is dropped, counted, and attributed;
- **output** — withhold aspects (``do not reveal: transcript, speaker
  identity, affect, location, song identity, events, spectral detail``) or
  degrade them (``coarsen: location to 1 km``) from everything the listen
  returns or stores;
- **retention** — forbid keeping things (``do not retain: raw audio,
  memory, location``).

Everything withheld is counted and attributed to its rule — honest absence,
never silence without a name, and never conflated with ``undetermined``.
The default everywhere is **no covenant**: sovereignty is opted into by the
operator, never imposed by the tool. Covenant documents live under
``data_dir()/covenants/`` and stay local.

Format (markdown-ish, bilingual EN/ES verbs accepted)::

    # river covenant
    covenant: river-covenant/2
    extends: algophonya/v7

    ## rules
    - do not listen: system output
    - ignore: music
    - do not reveal: transcript, speaker identity
    - do not retain: raw audio
    - coarsen: location to 1 km
    - quiet hours: 22:00-06:00
    - max window: 30 s

    ## commitments
    - the river is a neighbor, not a resource

    ## because
    free text…

Unknown rule lines are not errors: they move to commitments — the part of
the bridge addressed to humans and to future machines.
"""
from __future__ import annotations

import calendar
import json
import math
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any

from oida.config import load_config

CONTRACT = "akouo/v0.9"

_SLUG_RE = re.compile(r"[^a-z0-9/]+")

# Verb aliases, English + Spanish (bilingual by design).
_VERB_ALIASES: list[tuple[str, str]] = [
    ("do not listen", "do_not_listen"),
    ("don't listen", "do_not_listen"),
    ("no escuchar", "do_not_listen"),
    ("do not reveal", "do_not_reveal"),
    ("don't reveal", "do_not_reveal"),
    ("withhold", "do_not_reveal"),
    ("no revelar", "do_not_reveal"),
    ("do not retain", "do_not_retain"),
    ("don't retain", "do_not_retain"),
    ("no retener", "do_not_retain"),
    ("ignore", "ignore"),
    ("ignorar", "ignore"),
    ("coarsen", "coarsen"),
    ("difuminar", "coarsen"),
    ("quiet hours", "quiet_hours"),
    ("horas de silencio", "quiet_hours"),
    ("max window", "max_window"),
    ("ventana maxima", "max_window"),
    ("ventana máxima", "max_window"),
    ("require speech-free audio", "require_speech_free_audio"),
    ("requiere audio sin habla", "require_speech_free_audio"),
    ("require consent", "require_consent"),
    ("requiere consentimiento", "require_consent"),
]

_SOURCE_ALIASES = {
    "microphone": "microphone", "mic": "microphone", "micrófono": "microphone", "microfono": "microphone",
    "daw": "daw-bus", "daw-bus": "daw-bus", "daw bus": "daw-bus",
    "system output": "system-output", "system-output": "system-output", "system": "system-output",
    "salida del sistema": "system-output", "sistema": "system-output",
    "file": "file", "files": "file", "archivo": "file", "archivos": "file",
    "remote": "remote", "remote ear": "remote", "remoto": "remote", "phone": "remote",
}

_CLASS_ALIASES = {
    "speech": "speech", "voices": "speech", "voice": "speech", "voz": "speech", "voces": "speech", "habla": "speech",
    "music": "music", "música": "music", "musica": "music",
}

_ASPECT_ALIASES = {
    "transcript": "transcript", "transcripts": "transcript", "words": "transcript", "transcripción": "transcript", "transcripcion": "transcript",
    "speaker identity": "speaker-identity", "speaker-identity": "speaker-identity", "identity": "speaker-identity",
    "who is speaking": "speaker-identity", "identidad": "speaker-identity",
    "affect": "affect", "emotion": "affect", "emotions": "affect", "afecto": "affect", "emoción": "affect", "emocion": "affect",
    "location": "location", "place": "location", "lugar": "location", "ubicación": "location", "ubicacion": "location",
    "song identity": "song-identity", "song-identity": "song-identity", "songid": "song-identity",
    "music identity": "song-identity", "canción": "song-identity", "cancion": "song-identity",
    "events": "events", "eventos": "events",
    "spectral detail": "spectral-detail", "spectral-detail": "spectral-detail", "features": "spectral-detail", "espectro": "spectral-detail",
    "low-res spectral": "low-res-spectral", "low-res-spectral": "low-res-spectral",
    "low res spectral": "low-res-spectral", "low_res_spectral": "low-res-spectral",
    "espectro de baja resolución": "low-res-spectral", "espectro de baja resolucion": "low-res-spectral",
}

_RETAIN_ALIASES = {
    "raw audio": "raw-audio", "raw-audio": "raw-audio", "audio": "raw-audio", "audio crudo": "raw-audio",
    "memory": "memory", "memories": "memory", "memoria": "memory", "memorias": "memory",
    "location": "location", "lugar": "location", "ubicación": "location", "ubicacion": "location",
    "low-res spectral": "low-res-spectral", "low-res-spectral": "low-res-spectral",
    "low res spectral": "low-res-spectral", "low_res_spectral": "low-res-spectral",
    "espectro de baja resolución": "low-res-spectral", "espectro de baja resolucion": "low-res-spectral",
}

_SECTION_ALIASES = {
    "rules": "rules", "reglas": "rules",
    "commitments": "commitments", "compromisos": "commitments",
    "because": "because", "porque": "because", "por qué": "because", "por que": "because",
}


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_POLICY_FENCE_RE = re.compile(r"^`{3,}\s*(?:auditum-policy-v1|listening-controls-v1)\s*$", re.MULTILINE)
_QUIET_TZ_RE = re.compile(r"^(UTC|Z|(?:UTC\s*)?([+-])([01]\d|2[0-3]):?([0-5]\d))$", re.IGNORECASE)


def _fence_declares_policy_id(raw_text: str) -> bool:
    """True when the fenced policy block explicitly declares policy_id/id/profile_id."""
    lines = raw_text.splitlines()
    active_len = 0
    body: list[str] = []
    for idx, line in enumerate(lines):
        stripped = line[1:] if (idx == 0 and line.startswith("\ufeff")) else line
        if active_len:
            cm = re.fullmatch(r"(`{3,})\s*", stripped)
            if cm and len(cm.group(1)) >= active_len:
                break
            body.append(stripped)
            continue
        om = re.fullmatch(r"(`{3,})\s*(?:auditum-policy-v1|listening-controls-v1)\s*", stripped)
        if om:
            active_len = len(om.group(1))
    content = "\n".join(body).strip()
    if not content:
        return False
    if content.startswith("{"):
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            return False
        return isinstance(parsed, dict) and any(k in parsed for k in ("policy_id", "id", "profile_id"))
    return bool(re.search(r"^(?:policy_id|id|profile_id)\s*:", content, re.MULTILINE))


def _quiet_hours_to_utc(sh: int, sm: int, eh: int, em: int, offset_minutes: int) -> dict[str, int]:
    start_utc = (sh * 60 + sm - offset_minutes) % 1440
    end_utc = (eh * 60 + em - offset_minutes) % 1440
    return {
        "start_hour": start_utc // 60,
        "start_minute": start_utc % 60,
        "end_hour": end_utc // 60,
        "end_minute": end_utc % 60,
    }


@dataclass
class Covenant:
    """A parsed listening covenant: identity, executable rules, carried commitments."""

    id: str
    name: str
    version: str | None = None
    extends: list[str] = field(default_factory=list)
    rules: list[dict[str, Any]] = field(default_factory=list)
    commitments: list[str] = field(default_factory=list)
    because: str = ""
    sha256: str = ""
    raw_text: str | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "contract": CONTRACT,
            "extends": list(self.extends),
            "rules": [dict(rule) for rule in self.rules],
            "commitments": list(self.commitments),
            "because": self.because,
            "source_sha256": self.sha256,
        }

    def reference(self) -> dict[str, Any]:
        """Identity-only block for events and records: no rules text, no content."""
        ref: dict[str, Any] = {"id": self.id, "name": self.name, "sha256": self.sha256}
        if self.version:
            ref["version"] = self.version
        if self.extends:
            ref["extends"] = list(self.extends)
        ref["commitments"] = len(self.commitments)
        return ref

    def rules_for(self, verb: str) -> list[dict[str, Any]]:
        return [rule for rule in self.rules if rule.get("verb") == verb]

    def to_auditum_policy(self) -> dict[str, Any]:
        """Compile this covenant into a schema-valid ``auditum.policy/1`` bundle.

        If the original markdown carries an explicit ``auditum-policy-v1`` or
        ``listening-controls-v1`` control fence, delegates directly to
        ``auditum.compile_listening_markdown()``. Otherwise maps executable
        covenant rules into ``auditum.policy/1`` constraints without emitting
        raw covenant prose, validates via ``auditum.validate_policy()``, and
        returns the same wrapper shape as ``compile_listening_markdown()``.
        """
        import auditum

        # Auditum ignores the BOM for fence matching but hashes the original UTF-8.
        if isinstance(self.raw_text, str) and _POLICY_FENCE_RE.search(self.raw_text.removeprefix("\ufeff")):
            compiled = auditum.compile_listening_markdown(self.raw_text)
            auto_pid = f"policy:{compiled['source_document_sha256'][:16]}"
            if compiled["policy_id"] == auto_pid and self.id and not _fence_declares_policy_id(self.raw_text):
                compiled = auditum.compile_listening_markdown(self.raw_text, policy_id=self.id[:256])
            return compiled

        source_sha = self.sha256
        if not _SHA256_RE.fullmatch(source_sha):
            canonical = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
            source_sha = sha256(canonical).hexdigest()

        forbidden: set[str] = set()
        isolate: set[str] = set()
        media_policy: dict[str, Any] = {}
        feature_policy: dict[str, Any] = {}
        redaction_policy: dict[str, Any] = {}
        opacity: dict[str, Any] = {
            "forbid_policy_prose_in_public_layers": True,
            "forbid_silent_omission": True,
        }
        window_caps: list[float] = []
        quiet_ranges_utc: list[dict[str, int]] = []
        local_quiet_ranges: list[dict[str, str]] = []
        coarsen_kms: list[float] = []

        for rule in self.rules:
            verb = rule.get("verb")
            subjects = set(rule.get("subjects") or [])
            args = rule.get("args") if isinstance(rule.get("args"), dict) else {}
            if verb == "ignore":
                if "speech" in subjects:
                    forbidden.update({"speech_transcript", "speaker_identity", "speaker_biometrics"})
                    isolate.update({"transcript", "identity", "biometric"})
            elif verb == "do_not_reveal":
                if "transcript" in subjects:
                    forbidden.add("speech_transcript")
                    isolate.add("transcript")
                if "speaker-identity" in subjects:
                    forbidden.add("speaker_identity")
                    isolate.add("identity")
                if "affect" in subjects:
                    forbidden.add("affect")
                if "location" in subjects:
                    forbidden.add("exact_location")
                    isolate.add("location")
                if "song-identity" in subjects:
                    forbidden.add("song_identity")
                if "events" in subjects:
                    forbidden.add("raw_events")
                if "spectral-detail" in subjects:
                    forbidden.add("spectral_detail")
                    feature_policy["allow_low_res_spectral"] = False
                if "low-res-spectral" in subjects:
                    feature_policy["allow_low_res_spectral"] = False
            elif verb == "do_not_retain":
                if "raw-audio" in subjects:
                    media_policy["allowed_statuses"] = ["withheld", "absent"]
                    media_policy["forbid_audio_previews"] = True
                    forbidden.add("inline_audio")
                    feature_policy["forbid_reconstructable_features"] = True
                if "location" in subjects:
                    forbidden.add("exact_location")
                    isolate.add("location")
                if "low-res-spectral" in subjects:
                    feature_policy["allow_low_res_spectral"] = False
                if "memory" in subjects:
                    opacity["coded_silence_default_outcome"] = "refuse"
            elif verb == "coarsen" and "location" in subjects:
                try:
                    km = float(args.get("km", 0.0) or 0.0)
                except (TypeError, ValueError):
                    km = 0.0
                if math.isfinite(km) and km >= 0:
                    coarsen_kms.append(km)
            elif verb == "max_window":
                try:
                    secs = float(args.get("seconds", 0.0) or 0.0)
                except (TypeError, ValueError):
                    secs = 0.0
                if math.isfinite(secs) and secs > 0:
                    window_caps.append(secs)
            elif verb == "quiet_hours":
                try:
                    sh, sm = (int(part) for part in str(args.get("start")).split(":"))
                    eh, em = (int(part) for part in str(args.get("end")).split(":"))
                except (TypeError, ValueError):
                    continue
                if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= em <= 59 and (0 <= eh <= 23 or (eh == 24 and em == 0))):
                    continue
                offset = args.get("utc_offset_minutes")
                if isinstance(offset, int) and not isinstance(offset, bool):
                    quiet_ranges_utc.append(_quiet_hours_to_utc(sh, sm, eh, em, offset))
                elif (sh * 60 + sm) % 1440 == (eh * 60 + em) % 1440:
                    # Equal endpoints (including 00:00-24:00) denote a full-day quiet
                    # window in every timezone, so enforce it faithfully in UTC too.
                    quiet_ranges_utc.append(
                        {"start_hour": 0, "start_minute": 0, "end_hour": 0, "end_minute": 0}
                    )
                    local_quiet_ranges.append(
                        {"start": f"{sh:02d}:{sm:02d}", "end": f"{eh:02d}:{em:02d}", "timezone": "local"}
                    )
                else:
                    # Floating local clock time cannot be represented honestly as quiet_hours_utc.
                    local_quiet_ranges.append(
                        {"start": f"{sh:02d}:{sm:02d}", "end": f"{eh:02d}:{em:02d}", "timezone": "local"}
                    )
            elif verb == "require_speech_free_audio":
                media_policy["require_speech_free"] = True

        if window_caps:
            media_policy["max_window_ms"] = min(window_caps) * 1000.0
        if quiet_ranges_utc:
            media_policy["quiet_hours_utc"] = quiet_ranges_utc
        if isolate:
            redaction_policy["isolate_categories"] = sorted(isolate)
        if coarsen_kms:
            redaction_policy["location_coarsening_km"] = max(coarsen_kms)

        constraints: dict[str, Any] = {"opacity_and_silence": opacity}
        if forbidden:
            constraints["forbidden_extractions"] = sorted(forbidden)
        if media_policy:
            constraints["media_policy"] = media_policy
        if feature_policy:
            constraints["feature_policy"] = feature_policy
        if redaction_policy:
            constraints["redaction_policy"] = redaction_policy

        policy_doc: dict[str, Any] = {
            "schema": auditum.POLICY_SCHEMA,
            "policy_id": str(self.id or "covenant")[:256],
            "source_grammar": "oida-covenant-v1",
            "source_document_sha256": source_sha,
            "constraints": constraints,
        }
        if self.version:
            policy_doc["policy_version"] = str(self.version)[:64]
        if local_quiet_ranges:
            policy_doc["ext"] = {"oida.covenant/1": {"local_quiet_hours": local_quiet_ranges}}

        validated = auditum.validate_policy(policy_doc)
        profile_sha = auditum.policy_profile_sha256(validated)
        return {
            "policy": validated,
            "policy_id": validated["policy_id"],
            "source_document_sha256": validated["source_document_sha256"],
            "policy_profile_sha256": profile_sha,
        }


def _slugify(value: str) -> str:
    return _SLUG_RE.sub("-", value.strip().lower()).strip("-") or "covenant"


def _match_verb(line: str) -> tuple[str, str] | None:
    lowered = line.lower()
    for alias, verb in _VERB_ALIASES:
        if lowered.startswith(alias):
            rest = line[len(alias):].strip()
            if rest.startswith(":"):
                rest = rest[1:].strip()
            return verb, rest
    return None


def _split_subjects(rest: str) -> list[str]:
    parts = re.split(r"[,;·]| and | y ", rest)
    return [part.strip().lower() for part in parts if part.strip()]


def _parse_rule(line: str) -> dict[str, Any] | None:
    """Parse one rule line; None means the line becomes a commitment."""
    matched = _match_verb(line)
    if matched is None:
        return None
    verb, rest = matched
    rule: dict[str, Any] = {"verb": verb, "text": line}
    if verb == "require_speech_free_audio":
        if rest:
            return None
    elif verb == "do_not_listen":
        subjects = [_SOURCE_ALIASES.get(s) for s in _split_subjects(rest)]
        subjects = [s for s in subjects if s]
        if not subjects:
            return None
        rule["subjects"] = subjects
    elif verb == "ignore":
        subjects = [_CLASS_ALIASES.get(s) for s in _split_subjects(rest)]
        subjects = [s for s in subjects if s]
        if not subjects:
            return None
        rule["subjects"] = subjects
    elif verb == "do_not_reveal":
        subjects = [_ASPECT_ALIASES.get(s) for s in _split_subjects(rest)]
        subjects = [s for s in subjects if s]
        if not subjects:
            return None
        rule["subjects"] = subjects
    elif verb == "do_not_retain":
        subjects = [_RETAIN_ALIASES.get(s) for s in _split_subjects(rest)]
        subjects = [s for s in subjects if s]
        if not subjects:
            return None
        rule["subjects"] = subjects
    elif verb == "coarsen":
        match = re.search(r"location|lugar|ubicaci[oó]n", rest, re.IGNORECASE)
        km = re.search(
            r"(?<![0-9.])([0-9]{1,7}(?:\.[0-9]{1,6})?)(?![0-9.])"
            r"\s*(km|kilometers?|kil[oó]metros?)",
            rest,
            re.IGNORECASE,
        )
        if not match or not km:
            return None
        rule["subjects"] = ["location"]
        rule["args"] = {"km": float(km.group(1))}
    elif verb == "quiet_hours":
        match = re.search(r"([0-2]?\d:[0-5]\d)\s*[-–a]+\s*([0-2]?\d:[0-5]\d)", rest)
        if not match:
            return None
        args: dict[str, Any] = {"start": match.group(1), "end": match.group(2)}
        tail = rest[match.end():].strip()
        if tail:
            tz_match = _QUIET_TZ_RE.fullmatch(tail)
            if not tz_match:
                return None
            if tz_match.group(1).upper() in ("UTC", "Z"):
                args["utc_offset_minutes"] = 0
                args["timezone"] = "UTC"
            else:
                sign = -1 if tz_match.group(2) == "-" else 1
                hh = int(tz_match.group(3))
                mm = int(tz_match.group(4))
                args["utc_offset_minutes"] = sign * (hh * 60 + mm)
                args["timezone"] = f"{tz_match.group(2)}{hh:02d}:{mm:02d}"
        rule["args"] = args
    elif verb == "max_window":
        match = re.search(
            r"(?<![0-9.])([0-9]{1,7}(?:\.[0-9]{1,6})?)(?![0-9.])\s*s?",
            rest,
        )
        if not match:
            return None
        rule["args"] = {"seconds": float(match.group(1))}
    elif verb == "require_consent":
        rule["subjects"] = _split_subjects(rest) or ["capture"]
    return rule


def parse_covenant(text: str, *, fallback_name: str = "covenant") -> Covenant:
    """Parse a covenant document. Tolerant by design: unknown rule lines are
    moved to commitments — the bridge language does not reject what it cannot
    yet execute."""
    name = fallback_name
    covenant_id: str | None = None
    extends: list[str] = []
    rules: list[dict[str, Any]] = []
    commitments: list[str] = []
    because_lines: list[str] = []
    section = "rules"  # a bare list of lines reads as rules-then-commitments

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("## "):
            section = _SECTION_ALIASES.get(line[3:].strip().lower(), "commitments")
            continue
        if line.startswith("# "):
            name = line[2:].strip() or name
            continue
        lowered = line.lower()
        if lowered.startswith("covenant:"):
            covenant_id = line.split(":", 1)[1].strip()
            continue
        if lowered.startswith("extends:"):
            extends.extend(_split_subjects(line.split(":", 1)[1]))
            continue
        body = line[2:].strip() if line.startswith("- ") else line
        if section == "because":
            because_lines.append(body)
            continue
        if section == "commitments":
            commitments.append(body)
            continue
        rule = _parse_rule(body)
        if rule is None:
            commitments.append(body)
        else:
            rules.append(rule)

    version = None
    if covenant_id and "/" in covenant_id:
        version = covenant_id.rsplit("/", 1)[1]
    return Covenant(
        id=covenant_id or _slugify(name),
        name=name,
        version=version,
        extends=extends,
        rules=rules,
        commitments=commitments,
        because="\n".join(because_lines),
        sha256=sha256(text.encode("utf-8")).hexdigest(),
        raw_text=text,
    )


# ---------------------------------------------------------------------------
# the engine: four gates
# ---------------------------------------------------------------------------

_PASS_BY_ASPECT = {
    "transcript": {"transcribe"},
    "speaker-identity": {"transcribe", "speech"},
    "affect": {"speech", "music"},  # Both recipes solicit affective interpretation.
    "events": {"events"},
    "song-identity": set(),  # enforced at the songid toggle, not a MOSS pass
}

_PASS_BY_CLASS = {
    "speech": {"transcribe", "speech"},
    "music": {"music"},
}


class CovenantEngine:
    """Applies one parsed covenant at the four gates. Stateless between calls;
    every application returns what acted and what was withheld, so callers can
    put honest absence on the record."""

    def __init__(self, covenant: Covenant) -> None:
        self.covenant = covenant

    # -- input gate ---------------------------------------------------------
    def refuse_source(self, source_type: str) -> str | None:
        """Return the refusing rule text when the covenant refuses this source."""
        normalized = {
            "daw_bus": "daw-bus",
            "live_input": "microphone",
            "system_output": "system-output",
            "buffer": "microphone",
            "file": "file",
            "external_stream": "system-output",
        }.get(str(source_type), str(source_type))
        for rule in self.covenant.rules_for("do_not_listen"):
            if normalized in rule.get("subjects", []):
                return str(rule["text"])
        return None

    def refuse_quiet_hours(self, *, now: time.struct_time | None = None) -> str | None:
        local_moment = now or time.localtime()
        local_minutes = local_moment.tm_hour * 60 + local_moment.tm_min
        utc_now: datetime | None = None
        for rule in self.covenant.rules_for("quiet_hours"):
            args = rule.get("args", {})
            try:
                sh, sm = (int(part) for part in str(args.get("start")).split(":"))
                eh, em = (int(part) for part in str(args.get("end")).split(":"))
            except (TypeError, ValueError):
                continue
            offset = args.get("utc_offset_minutes")
            if isinstance(offset, int) and not isinstance(offset, bool):
                if utc_now is None:
                    if now is None:
                        utc_now = datetime.now(timezone.utc)
                    elif getattr(now, "tm_gmtoff", None) is not None:
                        utc_now = datetime.fromtimestamp(
                            calendar.timegm(now) - now.tm_gmtoff, timezone.utc
                        )
                    else:
                        utc_now = datetime.fromtimestamp(time.mktime(now), timezone.utc)
                shifted = utc_now + timedelta(minutes=offset)
                minutes = shifted.hour * 60 + shifted.minute
            else:
                minutes = local_minutes
            start, end = sh * 60 + sm, eh * 60 + em
            # Auditum defines equal endpoints as a full day of quiet.
            inside = start <= minutes < end if start < end else (minutes >= start or minutes < end)
            if inside:
                return str(rule["text"])
        return None

    def refuse_missing_consent(self, *, consent_granted: bool = False) -> str | None:
        """Return the refusing rule text when the covenant requires explicit consent."""
        if consent_granted:
            return None
        for rule in self.covenant.rules_for("require_consent"):
            return str(rule["text"])
        return None

    def speech_privacy_rule(self) -> str | None:
        rules = self.covenant.rules_for("require_speech_free_audio")
        return rules[0]["text"] if rules else None

    def forbids_speech(self) -> bool:
        """True when speech routes or speech disclosures are barred by this covenant."""
        aspects = self._withheld_aspects()
        return (
            "speech" in self._ignored_classes()
            or "transcript" in aspects
            or "speaker-identity" in aspects
        )

    def redact_audio_route(
        self, audio_route: dict[str, Any] | None
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """Redact covenant-forbidden classes/aspects from a pre-listen audio decision."""
        if not isinstance(audio_route, dict):
            return audio_route, []
        redacted = json.loads(json.dumps(audio_route))
        withheld: list[dict[str, Any]] = []
        aspects = self._withheld_aspects()
        classes = self._ignored_classes()

        if self.forbids_speech():
            rule = "ignore" if "speech" in classes else "do_not_reveal"
            subject = (
                "speech"
                if "speech" in classes
                else ("speaker-identity" if "speaker-identity" in aspects else "transcript")
            )
            redacted["allow_speech"] = False
            answers = redacted.get("answers")
            if isinstance(answers, dict):
                answers.pop("speech", None)
                kind_ans = answers.get("kind")
                if isinstance(kind_ans, dict):
                    probs = kind_ans.get("probabilities")
                    if isinstance(probs, dict):
                        probs.pop("speech", None)
                    if kind_ans.get("choice") == "speech":
                        kind_ans["choice"] = None
            if (
                redacted.get("kind") == "speech"
                or redacted.get("preset") == "voice"
                or redacted.get("primary_ear") == "voice-speech-listening"
            ):
                redacted["kind"] = None
                redacted["preset"] = "basic"
                redacted["primary_ear"] = None
                redacted["withheld"] = True
                redacted["reason"] = (
                    f"Speech audio decision withheld under covenant {self.covenant.id}."
                )
                withheld.append({"rule": rule, "subject": subject, "count": 1})

        if "music" in classes:
            answers = redacted.get("answers")
            if isinstance(answers, dict):
                kind_ans = answers.get("kind")
                if isinstance(kind_ans, dict):
                    probs = kind_ans.get("probabilities")
                    if isinstance(probs, dict):
                        probs.pop("music", None)
                    if kind_ans.get("choice") == "music":
                        kind_ans["choice"] = None
            if (
                redacted.get("kind") == "music"
                or redacted.get("preset") == "music"
                or redacted.get("primary_ear") == "musical-aesthetic-listening"
            ):
                redacted["kind"] = None
                redacted["preset"] = "basic"
                redacted["primary_ear"] = None
                redacted["withheld"] = True
                redacted["reason"] = (
                    f"Music audio decision withheld under covenant {self.covenant.id}."
                )
                withheld.append({"rule": "ignore", "subject": "music", "count": 1})

        return redacted, withheld

    def clamp_window(self, seconds: float | None) -> tuple[float | None, str | None]:
        cap = self.max_window_seconds()
        if cap is not None and seconds is not None and float(seconds) > cap:
            rule = next(
                (
                    item
                    for item in self.covenant.rules_for("max_window")
                    if float(item.get("args", {}).get("seconds", 0) or 0) == cap
                ),
                None,
            )
            return cap, str(rule.get("text") if rule else f"max window: {cap:g} s")
        return seconds, None

    def max_window_seconds(self) -> float | None:
        caps = [
            float(rule.get("args", {}).get("seconds", 0) or 0)
            for rule in self.covenant.rules_for("max_window")
        ]
        positive = [cap for cap in caps if cap > 0]
        return min(positive) if positive else None

    # -- content + output gates over the perception passes -------------------
    def _withheld_aspects(self) -> list[str]:
        out: list[str] = []
        for rule in self.covenant.rules_for("do_not_reveal"):
            out.extend(rule.get("subjects", []))
        return out

    def _ignored_classes(self) -> list[str]:
        out = ["speech"] if self.speech_privacy_rule() else []
        for rule in self.covenant.rules_for("ignore"):
            out.extend(rule.get("subjects", []))
        return out

    def filter_passes(self, passes: list[str]) -> tuple[list[str], list[str]]:
        """Remove perception passes the covenant makes pointless or forbidden —
        the strongest form of withholding: never computed at all."""
        blocked: set[str] = set()
        applied: list[str] = []
        for aspect in self._withheld_aspects():
            hit = _PASS_BY_ASPECT.get(aspect, set()) & set(passes)
            if hit:
                blocked |= hit
                applied.append(f"do_not_reveal:{aspect}")
        for cls in self._ignored_classes():
            hit = _PASS_BY_CLASS.get(cls, set()) & set(passes)
            if hit:
                blocked |= hit
                applied.append(f"ignore:{cls}")
        return [p for p in passes if p not in blocked], applied

    def redact_perception(self, perception: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Drop withheld/ignored material from a perception report before any
        claim is built. Returns (redacted, withheld-entries)."""
        redacted = json.loads(json.dumps(perception))
        withheld: list[dict[str, Any]] = []

        def _drop(section: str, rule: str, subject: str) -> None:
            value = redacted.get(section)
            present = bool(value) and (not isinstance(value, dict) or value.get("present") is not False)
            if section in redacted and present:
                redacted[section] = {"present": False, "withheld": True} if isinstance(value, dict) else None
                withheld.append({"rule": rule, "subject": subject, "count": 1})

        aspects = self._withheld_aspects()
        classes = self._ignored_classes()
        if "transcript" in aspects or "speaker-identity" in aspects or "speech" in classes:
            rule = "ignore" if "speech" in classes else "do_not_reveal"
            subject = "speech" if "speech" in classes else "transcript"
            _drop("transcript", rule, subject)
            if "speech" in classes or "speaker-identity" in aspects:
                _drop("speech", rule, "speech" if "speech" in classes else "speaker-identity")
            observations = redacted.get("host_observations")
            if isinstance(observations, list):
                kept = []
                removed = 0
                for item in observations:
                    speech_content = isinstance(item, dict) and (
                        item.get("speech_content") is True
                        or str(item.get("source") or "").lower() == "transcript"
                    )
                    trusted_non_speech_measurement = isinstance(item, dict) and (
                        str(item.get("category") or "").lower() == "measured"
                        and str(item.get("source") or "").lower() in {"dsp", "metadata", "human"}
                        and not speech_content
                    )
                    if speech_content or ("speech" in classes and not trusted_non_speech_measurement):
                        removed += 1
                    else:
                        kept.append(item)
                if removed:
                    redacted["host_observations"] = kept
                    withheld.append({"rule": rule, "subject": subject, "count": removed})
            caption = redacted.get("caption")
            if isinstance(caption, dict) and caption.get("speech_content"):
                if caption.get("dense") or caption.get("brief"):
                    withheld.append({"rule": rule, "subject": subject, "count": 1})
                redacted["caption"] = {
                    "dense": None,
                    "brief": None,
                    "speech_content": True,
                    "withheld": True,
                }
        if "affect" in aspects:
            # The host may already have run these tasks before admission.
            for section in ("music", "speech"):
                _drop(section, "do_not_reveal", "affect")
            observations = redacted.get("host_observations")
            if isinstance(observations, list):
                kept = [o for o in observations if not isinstance(o, dict) or o.get("category") != "interpreted"]
                if len(kept) < len(observations):
                    redacted["host_observations"] = kept
                    withheld.append({"rule": "do_not_reveal", "subject": "affect", "count": len(observations) - len(kept)})
        if "music" in classes:
            _drop("music", "ignore", "music")
        if "events" in aspects:
            events = redacted.get("events")
            if isinstance(events, list) and events:
                withheld.append({"rule": "do_not_reveal", "subject": "events", "count": len(events)})
                redacted["events"] = []
        if "spectral-detail" in aspects:
            dsp = redacted.get("dsp")
            if isinstance(dsp, dict) and isinstance(dsp.get("features"), dict) and dsp["features"]:
                kept = {k: v for k, v in dsp["features"].items() if k in ("durationSeconds", "sampleRate", "channelCount")}
                withheld.append({"rule": "do_not_reveal", "subject": "spectral-detail", "count": max(1, len(dsp["features"]) - len(kept))})
                dsp["features"] = kept
        return redacted, withheld

    def redact_command_output(self, command_output: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Withhold claim categories the covenant refuses (affect → the
        interpreted category) after routing, before the event is built."""
        if "affect" not in self._withheld_aspects():
            return command_output, []
        redacted = json.loads(json.dumps(command_output))
        withheld: list[dict[str, Any]] = []
        from harness.akouo.command import summarize_visible_claims, synthesize_claims

        summary = redacted.get("claim_summary")
        if isinstance(summary, dict):
            dropped = summary.get("interpreted") or []
            if dropped:
                withheld.append({"rule": "do_not_reveal", "subject": "affect", "count": len(dropped)})
                summary["interpreted"] = []
                redacted["synthesis"] = synthesize_claims(summary, redacted.get("command", "/listen"))
        # A serialized command repeats the claims and their visible text in
        # every mode. Rebuild the display text from the permitted categories.
        for output in redacted.get("outputs") or []:
            claims = output.get("listening_claims") if isinstance(output, dict) else None
            if isinstance(claims, dict):
                claims["interpreted"] = []
                output["what_appears"] = summarize_visible_claims(claims)
        return redacted, withheld

    # -- location -------------------------------------------------------------
    def apply_location(self, location: dict[str, Any] | None) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        if location is None:
            return None, []
        aspects = self._withheld_aspects()
        retained = [s for rule in self.covenant.rules_for("do_not_retain") for s in rule.get("subjects", [])]
        if "location" in aspects or "location" in retained:
            return None, [{"rule": "do_not_reveal" if "location" in aspects else "do_not_retain", "subject": "location", "count": 1}]
        for rule in self.covenant.rules_for("coarsen"):
            if "location" in rule.get("subjects", []):
                try:
                    km = float(rule.get("args", {}).get("km", 1.0) or 1.0)
                except (TypeError, ValueError):
                    km = 1.0
                if not math.isfinite(km) or km <= 0:
                    km = 1.0
                lat = float(location["lat"])
                lon = float(location["lon"])
                lat_step = km / 111.32
                cos_lat = max(math.cos(math.radians(lat)), 1e-6)
                lon_step = lat_step / cos_lat
                coarse = dict(location)
                coarse_lat = round(round(lat / lat_step) * lat_step, 6)
                coarse_lon = round(round(lon / lon_step) * lon_step, 6)
                coarse["lat"] = max(-90.0, min(90.0, coarse_lat))
                coarse["lon"] = max(-180.0, min(180.0, coarse_lon))
                coarse["accuracy_m"] = max(float(location.get("accuracy_m") or 0.0), km * 1000.0)
                coarse["label"] = f"{location.get('label') or 'location'} (coarsened to {km:g} km)".strip()
                return coarse, [{"rule": "coarsen", "subject": "location", "count": 1}]
        return location, []

    # -- retention gate -------------------------------------------------------
    def forbids_retention(self, target: str) -> str | None:
        for rule in self.covenant.rules_for("do_not_retain"):
            if target in rule.get("subjects", []):
                return str(rule["text"])
        return None

    def forbids_song_identity(self) -> bool:
        return "song-identity" in self._withheld_aspects() or "music" in self._ignored_classes()

    def forbids_spectral_detail(self) -> bool:
        return "spectral-detail" in self._withheld_aspects()

    def forbids_low_res_spectral(self) -> bool:
        retained = [s for rule in self.covenant.rules_for("do_not_retain") for s in rule.get("subjects", [])]
        return "low-res-spectral" in self._withheld_aspects() or "low-res-spectral" in retained

    # -- the record ------------------------------------------------------------
    def event_block(self, *, rules_applied: list[str], withheld: list[dict[str, Any]]) -> dict[str, Any]:
        block = self.covenant.reference()
        if rules_applied:
            block["rules_applied"] = sorted(set(rules_applied))
        if withheld:
            block["withheld"] = withheld
        return block


# ---------------------------------------------------------------------------
# storage: data_dir()/covenants/*.md + active pointer
# ---------------------------------------------------------------------------

class CovenantStore:
    """File-based covenant library. Documents are plain text, local, and
    inspectable; ``active`` is a pointer file so 'which ethics is this ear
    under right now' has one answer."""

    def __init__(self, root: Path | None = None) -> None:
        base = root if root is not None else load_config().data_dir
        self.dir = Path(base) / "covenants"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.pointer = self.dir / "active.txt"
        self._lock = threading.RLock()

    def _atomic_write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".covenant-", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _path(self, name: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "covenant"
        if not safe.endswith(".md"):
            safe += ".md"
        return self.dir / safe

    def list(self) -> list[str]:
        with self._lock:
            return sorted(path.stem for path in self.dir.glob("*.md"))

    def read(self, name: str) -> str | None:
        with self._lock:
            path = self._path(name)
            # Preserve line endings and BOM for source hashes and commitment spans.
            return path.read_bytes().decode("utf-8") if path.exists() else None

    def save(self, name: str, text: str) -> Covenant:
        parsed = parse_covenant(text, fallback_name=name)
        with self._lock:
            self._atomic_write(self._path(name), text)
        return parsed

    def delete(self, name: str) -> bool:
        with self._lock:
            path = self._path(name)
            if not path.exists():
                return False
            active = self.active_name()
            if active is not None and (active == name or self._path(active) == path):
                self.activate(None)
            path.unlink()
            return True

    def activate(self, name: str | None) -> None:
        with self._lock:
            if name is None:
                self.pointer.unlink(missing_ok=True)
                return
            path = self._path(name)
            if not path.exists():
                raise FileNotFoundError(f"no covenant named {name!r}")
            self._atomic_write(self.pointer, path.stem)

    def active_name(self) -> str | None:
        with self._lock:
            if not self.pointer.exists():
                return None
            name = self.pointer.read_text(encoding="utf-8").strip()
            return name or None

    def active(self) -> Covenant | None:
        name = self.active_name()
        if not name:
            return None
        text = self.read(name)
        if text is None:
            return None
        return parse_covenant(text, fallback_name=name)

    def find_matching(self, policy_id: str, policy_sha256: str) -> Covenant | None:
        """Locate a local covenant matching an archive policy_ref by id and source SHA-256."""
        with self._lock:
            active = self.active()
            if active is not None and active.id == policy_id and active.sha256 == policy_sha256:
                return active
            for name in self.list():
                text = self.read(name)
                if text is None:
                    continue
                parsed = parse_covenant(text, fallback_name=name)
                if parsed.id == policy_id and parsed.sha256 == policy_sha256:
                    return parsed
        return None

    def engine(self, *, override_name: str | None = None) -> CovenantEngine | None:
        """The active engine — or one for a named covenant when a request
        pins it explicitly. None means the layer is empty: the default."""
        if override_name:
            text = self.read(override_name)
            if text is None:
                raise FileNotFoundError(f"no covenant named {override_name!r}")
            return CovenantEngine(parse_covenant(text, fallback_name=override_name))
        covenant = self.active()
        return CovenantEngine(covenant) if covenant else None
