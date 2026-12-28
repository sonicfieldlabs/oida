"""Cached-pass packaging delegates disclosure and imports to Akousmata."""

from __future__ import annotations

import base64
from typing import Any

from akousmata_app.auditum_io import export_auditum, import_auditum
from akousmata_app.bundles import export_bundle, import_bundle

AUDITUM_PASSES_CONTRACT = "oida/auditum-passes/v1"


def _resolve_selected_ids(store, selections) -> list[str]:
    if not isinstance(selections, list) or not 1 <= len(selections) <= 128:
        raise ValueError("Select 1–128 retained passes")
    ids: list[str] = []
    for selected in selections:
        if not isinstance(selected, dict) or set(selected) != {
            "record_ref",
            "listening_ref",
        }:
            raise ValueError("Each pass requires record_ref and listening_ref")
        record = store.get(selected["record_ref"])
        if record is None or not any(
            p.get("listening_id") == selected["listening_ref"]
            for p in record.get("auditum", {}).get("listenings", [])
        ):
            raise ValueError("Cached pass does not resolve to a retained account")
        ids.append(record["akousma_id"])
    return list(dict.fromkeys(ids))


def package_passes(store, selections, *, disclosure="private"):
    ids = _resolve_selected_ids(store, selections)
    result = export_bundle(store, ids, disclosure=disclosure)
    # Owner response only: never widen a public projection with private pass IDs.
    return {
        **result,
        "cached_passes": selections,
        "execution": "not_requested",
        "projection_owner": "akousmata",
    }


def receive(store, data, *, supported_contracts):
    return import_bundle(store, data, supported_contracts=supported_contracts)


def export_auditum_passes(
    store,
    selections,
    *,
    projection: str = "redacted",
    include_audio: bool = False,
    media_release_audience: str | None = None,
    media_release_authority: str | None = None,
    media_release_basis: str | None = None,
    strip_audiences: list[str] | None = None,
    authority: str | None = None,
) -> dict[str, Any]:
    """Export selected retained listening passes as verified ``.auditum`` projections."""
    ids = _resolve_selected_ids(store, selections)
    archives: list[dict[str, Any]] = []
    for rid in ids:
        exported = export_auditum(
            store,
            rid,
            projection=projection,
            include_audio=include_audio,
            media_release_audience=media_release_audience,
            media_release_authority=media_release_authority,
            media_release_basis=media_release_basis,
            strip_audiences=strip_audiences,
            authority=authority,
        )
        raw_bytes = exported.pop("archive_bytes", b"")
        exported["archive_base64"] = base64.b64encode(raw_bytes).decode("ascii")
        archives.append(exported)
    return {
        "contract": AUDITUM_PASSES_CONTRACT,
        "projection": projection,
        "archives": archives,
        "cached_passes": selections,
        "execution": "not_requested",
        "projection_owner": "akousmata",
    }


def receive_auditum(
    store,
    data: bytes,
    *,
    verify_signatures: bool = False,
    import_akousma: bool = False,
) -> dict[str, Any]:
    """Verify and ingest an Auditum Record (SFL profile or external Tier 0)."""
    return import_auditum(
        store,
        data,
        verify_signatures=verify_signatures,
        import_akousma=import_akousma,
    )
