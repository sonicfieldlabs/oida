"""Inspect the actual contents of a verified Auditum archive before retention or handoff."""

import base64
import json
import re
from functools import cached_property
from typing import Any

from akousma.auditum_bridge import _audio_field, _audio_string


_LOCATION_WORDS = {
    "location", "place", "gps", "latitude", "longitude", "lat", "lon", "lng",
    "latlon", "latlng", "coordinate", "coordinates", "coords",
}
_OTHER_INLINE_AUDIO = re.compile(
    r"(?:aac|aif|alac|amr|m4b|oga|vorbis|weba|webm|wma|pcm(?:[suf]\d{1,2}(?:le|be)?))"
    r"(?:base64|b64|bytes|data|samples)"
)


def _retained_field(key: str, item: Any, targets: set[str]) -> None:
    if item is None or (key == "location_cleared" and item is True):
        return
    # A field can be a qualified extension name, a path or a camelCase key.
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).casefold()
    words = re.split(r"[^a-z0-9]+", name)
    if any(word in _LOCATION_WORDS or word.startswith("geo") for word in words):
        targets.add("location")
    # Use the same codec/encoding aliases as the exporter, including legacy
    # archives that kept inline audio without a corresponding media entry.
    if (
        any(_audio_field(part) for part in re.split(r"[./:]", key))
        or _OTHER_INLINE_AUDIO.fullmatch("".join(words))
        or "".join(words) in {"pcm", "rawpcm", "audiosamples", "pcmsamples"}
        or (key == "samples" and isinstance(item, list))
    ):
        targets.add("raw-audio")


def _retained_fields(value: Any, targets: set[str]) -> None:
    """Inspect material values, including key/value overlays and detached disclosure paths."""
    if isinstance(value, list):
        for item in value:
            _retained_fields(item, targets)
    elif isinstance(value, dict):
        # A redacted profile can still identify the category of an omitted
        # disclosure. Only a disclosure with a payload retains that content.
        if value.get("category") == "location" and value.get("payload"):
            targets.add("location")
        if value.get("value") is not None:
            fields = [value.get("key"), value.get("namespace")]
            if isinstance(value.get("path"), list):
                fields.extend(value["path"])
            for key in fields:
                if isinstance(key, str):
                    _retained_field(key, value["value"], targets)
        for key, item in value.items():
            _retained_field(key, item, targets)
            _retained_fields(item, targets)
    elif _audio_string(value):
        targets.add("raw-audio")


class AuditumCandidate:
    """Verify one immutable upload and reuse its inspection across admission checks."""

    def __init__(self, data: bytes, *, json_envelope: bool = False):
        self.data = data
        self.json_envelope = json_envelope

    @cached_property
    def container(self):
        from akousma import auditum_bridge

        # Signature and current ledger checks still run during store admission.
        data = self.data
        if self.json_envelope:
            envelope = json.loads(data.decode("utf-8"))
            if not isinstance(envelope, dict) or not isinstance(envelope.get("archive_base64"), str):
                raise ValueError("Expected archive_base64")
            data = base64.b64decode(envelope["archive_base64"], validate=True)
        _, container, _ = auditum_bridge._open_container_any(data, verify_signatures=False)
        return container

    @cached_property
    def layers_and_disclosures(self):
        from akousma import auditum_bridge

        return auditum_bridge._extract_layers_and_disclosures(self.container)

    @cached_property
    def retained(self) -> frozenset[str]:
        from akousma import auditum_bridge as bridge
        from auditum import AuditumError
        from auditum.container import media_type_for_path
        from auditum.jcs import parse_json_strict

        manifest = self.container.manifest
        targets: set[str] = set()
        if any(media["status"] == "embedded" for media in manifest["media"]):
            targets.add("raw-audio")
        _retained_fields(manifest, targets)
        # Archive-only import preserves even earlier overlays and detached
        # disclosures that a later effective view may have cleared.
        layers, disclosures = self.layers_and_disclosures
        for obj in (*layers.values(), *disclosures.values()):
            _retained_fields(obj, targets)
        for path, entry in manifest["entries"].items():
            if entry["role"] in {"layer", "disclosure"}:
                continue
            mime = entry["media_type"].partition(";")[0].lower()
            if entry["role"] == "media" or mime.startswith("audio/") or media_type_for_path(path).startswith("audio/"):
                targets.add("raw-audio")
            elif path.lower().endswith(".json") or mime == "application/json" or mime.endswith("+json"):
                try:
                    value = parse_json_strict(self.container.payloads[path], path=path)
                except AuditumError as exc:
                    raise ValueError("Cannot inspect Auditum JSON for retention") from exc
                _retained_fields(value, targets)
            elif re.search(rb"data:audio/", self.container.payloads[path], re.IGNORECASE):
                # Text and preview entries may contain audio URIs outside JSON.
                targets.add("raw-audio")

        # A key and its value may be in different entries. Check the same
        # reconstructed SFL record and overlay payloads the store would admit.
        genesis = layers[manifest["genesis_id"]]
        if bridge.AUDITUM_AKOUSMA_PROFILE_ID in genesis.get("ext", {}):
            _retained_fields(bridge._decode_akousma(self.container), targets)
            _retained_fields(bridge._extract_overlays_from_layers(layers, disclosures), targets)
        return frozenset(targets)
