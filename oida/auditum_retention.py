"""Inspect the actual contents of a verified Auditum upload before retaining it."""

import base64
import json
from functools import cached_property
from typing import Any


_LOCATION_FIELDS = {
    "location", "location_set", "location_entries", "place", "gps", "geolocation",
    "latitude", "longitude", "lat", "lon", "lng", "coordinates",
}
_AUDIO_FIELDS = {
    "raw_audio", "audio_bytes", "audio_base64", "audio_samples", "pcm", "pcm_base64", "pcm_bytes",
}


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
        fields = {key for key, item in value.items() if item is not None}
        if value.get("value") is not None:
            fields.update(key for key in (value.get("key"), value.get("namespace")) if isinstance(key, str))
            if isinstance(value.get("path"), list):
                fields.update(key for key in value["path"] if isinstance(key, str))
        names = {key.casefold().replace("-", "_") for key in fields}
        if names & _LOCATION_FIELDS:
            targets.add("location")
        if names & _AUDIO_FIELDS or isinstance(value.get("samples"), list):
            targets.add("raw-audio")
        for item in value.values():
            _retained_fields(item, targets)
    elif isinstance(value, str) and value[:11].lower() == "data:audio/":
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
            elif path.endswith(".json") or mime == "application/json" or mime.endswith("+json"):
                try:
                    value = parse_json_strict(self.container.payloads[path], path=path)
                except AuditumError as exc:
                    raise ValueError("Cannot inspect Auditum JSON for retention") from exc
                _retained_fields(value, targets)

        # A key and its value may be in different entries. Check the same
        # reconstructed SFL record and overlay payloads the store would admit.
        genesis = layers[manifest["genesis_id"]]
        if bridge.AUDITUM_AKOUSMA_PROFILE_ID in genesis.get("ext", {}):
            _retained_fields(bridge._decode_akousma(self.container), targets)
            _retained_fields(bridge._extract_overlays_from_layers(layers, disclosures), targets)
        return frozenset(targets)
