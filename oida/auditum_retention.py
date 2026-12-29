"""Inspect the actual contents of a verified Auditum archive before retention or handoff."""

import base64
import json
import re
from functools import cached_property
from typing import Any

from akousma.auditum_bridge import has_inline_audio_payload, is_inline_audio_entry


_LOCATION_WORDS = {
    "location", "place", "gps", "latitude", "longitude", "lat", "lon", "lng",
    "latlon", "latlng", "coordinate", "coordinates", "coords",
}


def _location_field(key: str, item: Any) -> bool:
    if item is None or (key == "location_cleared" and item is True):
        return False
    # A field can be a qualified extension name, a path or a camelCase key.
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).casefold()
    words = re.split(r"[^a-z0-9]+", name)
    return any(word in _LOCATION_WORDS or word.startswith("geo") for word in words)


def _has_location_payload(value: Any) -> bool:
    """Inspect material values, including key/value overlays and detached disclosure paths."""
    if isinstance(value, list):
        return any(_has_location_payload(item) for item in value)
    if not isinstance(value, dict):
        return False
    # A redacted profile can still name an omitted disclosure category.
    if value.get("category") == "location" and value.get("payload"):
        return True
    if value.get("value") is not None:
        fields = [value.get("key"), value.get("namespace")]
        if isinstance(value.get("path"), list):
            fields.extend(value["path"])
        if any(isinstance(key, str) and _location_field(key, value["value"]) for key in fields):
            return True
    return any(_location_field(key, item) or _has_location_payload(item) for key, item in value.items())


def _retained_fields(value: Any, targets: set[str]) -> None:
    """Use the exporter's detector for all JSON, including detached and legacy fields."""
    if "raw-audio" not in targets and has_inline_audio_payload(value):
        targets.add("raw-audio")
    if "location" not in targets and _has_location_payload(value):
        targets.add("location")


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
            if (
                entry["role"] == "media" or mime.startswith("audio/") or media_type_for_path(path).startswith("audio/")
                or mime in {"video/webm", "application/ogg"} or path.lower().endswith((".webm", ".weba"))
            ):
                targets.add("raw-audio")
            elif path.lower().endswith(".json") or mime == "application/json" or mime.endswith("+json"):
                try:
                    value = parse_json_strict(self.container.payloads[path], path=path)
                except AuditumError as exc:
                    raise ValueError("Cannot inspect Auditum JSON for retention") from exc
                _retained_fields(value, targets)
            elif "raw-audio" not in targets and is_inline_audio_entry(
                path, self.container.payloads[path].decode("latin-1"),
            ):
                # Preserve ASCII encodings and URIs even in non-UTF-8 attachments.
                targets.add("raw-audio")

        # A key and its value may be in different entries. Check the same
        # reconstructed SFL record and overlay payloads the store would admit.
        genesis = layers[manifest["genesis_id"]]
        if bridge.AUDITUM_AKOUSMA_PROFILE_ID in genesis.get("ext", {}):
            _retained_fields(bridge._decode_akousma(self.container), targets)
            _retained_fields(bridge._extract_overlays_from_layers(layers, disclosures), targets)
        return frozenset(targets)

    @cached_property
    def reconstructability_states(self) -> frozenset[str]:
        """Resolve effective 5-state reconstructability for every feature ref and blob."""
        import auditum

        manifest = self.container.manifest
        layers, _ = self.layers_and_disclosures
        states: set[str] = set()
        referenced_paths: set[str] = set()
        referenced_shas: set[str] = set()

        for layer in layers.values():
            raw_refs = layer.get("feature_refs")
            if not isinstance(raw_refs, list):
                continue
            for fref in raw_refs:
                if not isinstance(fref, dict):
                    states.add("unknown")
                    continue
                if isinstance(fref.get("path"), str):
                    referenced_paths.add(fref["path"])
                elif isinstance(fref.get("sha256"), str):
                    referenced_shas.add(fref["sha256"].removeprefix("sha256:").lower())
                try:
                    states.add(auditum.effective_reconstructability(fref))
                except auditum.AuditumError:
                    states.add("unknown")

        for path, entry in manifest["entries"].items():
            if entry.get("role") != "feature":
                continue
            entry_sha = str(entry.get("sha256") or "").lower()
            if path not in referenced_paths and entry_sha not in referenced_shas:
                states.add("unknown")

        return frozenset(states)

    @cached_property
    def has_spectral_features(self) -> bool:
        """True when any layer references a spectral tensor or spectral descriptor."""
        layers, _ = self.layers_and_disclosures
        for layer in layers.values():
            for fref in layer.get("feature_refs") or []:
                if isinstance(fref, dict) and (
                    fref.get("representation_class") == "spectral_tensor" or "spectral" in fref
                ):
                    return True
        return False
