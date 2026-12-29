"""Cached-pass packaging delegates disclosure and imports to Akousmata."""

from __future__ import annotations

import base64
from typing import Any

from akousmata_app.auditum_io import export_auditum, import_auditum
from akousmata_app.bundles import export_bundle, import_bundle

from .contracts import validate_auditum_projection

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


def _resolve_governing_policies(
    store,
    record_id: str,
    *,
    covenant_store=None,
    explicit_policies: list[Any] | None = None,
) -> list[Any] | None:
    if explicit_policies is not None:
        return list(explicit_policies)
    if covenant_store is None:
        return None
    policies: list[Any] = []
    seen_profiles: set[str] = set()

    def _add(cov) -> None:
        compiled = cov.to_auditum_policy()
        profile_sha = compiled["policy_profile_sha256"]
        if profile_sha not in seen_profiles:
            seen_profiles.add(profile_sha)
            policies.append(compiled)

    record = store.get(record_id)
    cov_ref = record.get("covenant") if isinstance(record, dict) else None
    if (
        isinstance(cov_ref, dict)
        and isinstance(cov_ref.get("id"), str)
        and isinstance(cov_ref.get("sha256"), str)
    ):
        matched = covenant_store.find_matching(cov_ref["id"], cov_ref["sha256"])
        if matched is not None:
            _add(matched)
    return policies or None


def export_projection(
    store, record_id, *, projection, include_audio, media_release_audience=None,
    media_release_authority=None, media_release_basis=None, strip_audiences=None, authority=None,
    policies: list[Any] | None = None, covenant_store=None,
    allow_unverified_external_policy: bool = False,
):
    """All Oída downloads and handoffs cross the local owner boundary."""
    validate_auditum_projection(projection)
    if not isinstance(include_audio, bool):
        raise ValueError("include_audio must be a JSON boolean")
    if not isinstance(allow_unverified_external_policy, bool):
        raise ValueError("allow_unverified_external_policy must be a JSON boolean")
    for value in (media_release_audience, media_release_authority, media_release_basis, authority):
        if value is not None and (not isinstance(value, str) or not value.strip() or value != value.strip()):
            raise ValueError("Invalid export audience, authority or basis")
    if include_audio and not media_release_audience:
        raise ValueError("Audio export requires an explicit media_release_audience")
    audience = media_release_audience or "public"
    if audience == "owner_local" or len(audience) > 256:
        raise ValueError("Expected a non-local export audience")
    if strip_audiences is not None and (
        not isinstance(strip_audiences, list)
        or not all(isinstance(item, str) and item.strip() for item in strip_audiences)
    ):
        raise ValueError("strip_audiences must be a list of audience names")
    effective_policies = _resolve_governing_policies(
        store, record_id, covenant_store=covenant_store, explicit_policies=policies,
    )
    return export_auditum(
        store, record_id, projection=projection, include_audio=include_audio,
        local_only=False, media_release_audience=audience,
        media_release_authority=media_release_authority, media_release_basis=media_release_basis,
        strip_audiences=sorted({"owner_local", *(strip_audiences or [])}), authority=authority,
        policies=effective_policies,
        allow_unverified_external_policy=allow_unverified_external_policy,
    )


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
    policies: list[Any] | None = None,
    covenant_store=None,
    allow_unverified_external_policy: bool = False,
) -> dict[str, Any]:
    """Export selected retained listening passes as verified ``.auditum`` projections."""
    ids = _resolve_selected_ids(store, selections)
    archives: list[dict[str, Any]] = []
    for rid in ids:
        exported = export_projection(
            store,
            rid,
            projection=projection,
            include_audio=include_audio,
            media_release_audience=media_release_audience,
            media_release_authority=media_release_authority,
            media_release_basis=media_release_basis,
            strip_audiences=strip_audiences,
            authority=authority,
            policies=policies,
            covenant_store=covenant_store,
            allow_unverified_external_policy=allow_unverified_external_policy,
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
    audience: str | None = None,
) -> dict[str, Any]:
    """Verify and ingest an Auditum Record (SFL profile or external Tier 0)."""
    return import_auditum(
        store,
        data,
        verify_signatures=verify_signatures,
        import_akousma=import_akousma,
        audience=audience,
    )
