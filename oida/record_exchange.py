"""Owner-mediated local record handoff with durable, content-bound receipts."""

import base64
import hashlib
from typing import Literal
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from akousma import AkousmataStore
from akousma.listening_contracts import assert_supported_contracts
from akousma.record_evolution import next_record_errors
from akousma.listening_context import listening_context_errors
from oida.ensemble_runtime import load
from oida.auditum_retention import AuditumCandidate
from oida.contracts import AUDITUM_PROJECTIONS, AuditumProjection
from oida.operation_control import checkpoint
from oida.owner_journal import canonical

CONTRACT = "oida/record-exchange/v1"
AUDITUM_EXCHANGE_CONTRACT = "oida/auditum-exchange/v1"
REQUIRED = [
    CONTRACT,
    "earworm/akousma/v1.7",
    "earworm/listening-context/v1",
    "akouo/agent-report/v0.1",
]


class OfferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    record_id: str = Field(min_length=1, max_length=256)
    recipient_id: str = Field(min_length=1, max_length=256)
    supported_contracts: list[str] = Field(min_length=1, max_length=32)
    idempotency_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    permission_ref: str = Field(min_length=1, max_length=256)


class ExchangePacket(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    contract: Literal["oida/record-exchange/v1"]
    sender_id: str = Field(min_length=1, max_length=256)
    recipient_id: str = Field(min_length=1, max_length=256)
    idempotency_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    supported_contracts: list[str] = Field(min_length=1, max_length=32)
    required_contracts: list[str] = Field(min_length=1, max_length=32)
    permission_ref: str = Field(min_length=1, max_length=256)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    record: dict


class AuditumOfferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    record_id: str = Field(min_length=1, max_length=256)
    recipient_id: str = Field(min_length=1, max_length=256)
    idempotency_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    permission_ref: str = Field(min_length=1, max_length=256)
    projection: AuditumProjection = "redacted"
    include_audio: bool = False
    media_release_audience: str | None = Field(default=None, max_length=256)
    media_release_authority: str | None = Field(default=None, max_length=512)
    media_release_basis: str | None = Field(default=None, max_length=512)


class AuditumExchangePacket(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    contract: Literal["oida/auditum-exchange/v1"]
    sender_id: str = Field(min_length=1, max_length=256)
    recipient_id: str = Field(min_length=1, max_length=256)
    idempotency_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    permission_ref: str = Field(min_length=1, max_length=256)
    projection: AuditumProjection
    genesis_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_akousma_id: str = Field(min_length=1, max_length=256)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    archive_base64: str = Field(min_length=1)
    covenant_content_included: Literal[False] = False


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _verify_exchange_source(packet: AuditumExchangePacket, candidate: AuditumCandidate) -> None:
    """Verify content-bound declarations, without granting trust to the sender."""
    from akousma import auditum_bridge as bridge

    container = candidate.container
    manifest = container.manifest
    if manifest["genesis_id"] != packet.genesis_id or manifest["projection"] != packet.projection:
        raise ValueError("Auditum genesis or projection disagrees with exchange packet")
    layers, disclosures = candidate.layers_and_disclosures
    genesis = layers[packet.genesis_id]
    profile_id = bridge.AUDITUM_AKOUSMA_PROFILE_ID
    profile = genesis.get("ext", {}).get(profile_id)
    if (
        profile_id not in manifest.get("profiles", [])
        or not isinstance(profile, dict)
        or bridge.validate_auditum_akousma_profile(profile)
    ):
        raise ValueError("Auditum exchange requires an SFL genesis profile")
    if (
        profile["akousma_id"] != packet.source_akousma_id
        or f"urn:sfl:akousma:{packet.source_akousma_id}" not in manifest.get("logical_ids", [])
    ):
        raise ValueError("Auditum akousma_id disagrees with exchange packet")
    declarations = [
        d["digest"] for d in genesis.get("legacy_digests", [])
        if d["alg"] == "sha256" and d["canonicalization"] == "rfc8785-jcs"
    ]
    if declarations != [packet.source_sha256] or profile.get("legacy_source_sha256") != packet.source_sha256:
        raise ValueError("Auditum canonical source digest disagrees with exchange packet")
    if disclosures or any(
        entry["role"] in {"preview", "extension", "feature"} for entry in manifest["entries"].values()
    ):
        raise ValueError("Unapproved content in Auditum exchange")
    for media in manifest["media"]:
        if media["status"] == "external":
            raise ValueError("Exchange has no approved external resolver")
        if media["status"] == "embedded" and not any(
            r["genesis_id"] == packet.genesis_id and r["audience"] == packet.recipient_id
            and r["media_sha256"] == media["sha256"] and not r.get("revoked")
            for layer in layers.values() for r in layer.get("media_releases", [])
        ):
            raise ValueError("Missing media release declaration for this recipient")


def exchange_router(operations, journal, preflight, *, covenant_store=None):
    router = APIRouter()

    def validate_permission(record, ref):
        if (
            not ref.strip()
            or record.get("provenance", {}).get("consent_status") == "restricted"
        ):
            raise ValueError(
                "A nonrestricted source and explicit transfer permission are required"
            )
        # A handoff contains the whole record, so a content-withholding covenant
        # cannot be satisfied by selectively redacting a derived prompt.
        from oida.reasoning.evidence import covenant_blocks_untyped_prose

        if covenant_blocks_untyped_prose(record.get("covenant")):
            raise ValueError("Retained covenant prevents whole-record transfer")

    @router.get("/owner/exchange/capabilities")
    def capabilities():
        import auditum

        return dict(
            contract=CONTRACT,
            recipient_id=journal.producer_id,
            supported_contracts=REQUIRED,
            required_contracts=REQUIRED,
            transport="owner_mediated",
            execution="record_transfer_only",
            auditum=dict(
                contract=AUDITUM_EXCHANGE_CONTRACT,
                spec_version="v1.0-draft3",
                package_version=auditum.__version__,
                media_type="application/vnd.auditum+zip",
                projections=list(AUDITUM_PROJECTIONS),
                default_projection="redacted",
                policy_schema=auditum.POLICY_SCHEMA,
                reconstructability_gate=True,
                endpoints=dict(
                    offer="/owner/exchange/auditum-offer",
                    receive="/owner/exchange/auditum-receive",
                    export="/akousmata/auditum/export",
                    import_archive="/akousmata/auditum/import",
                    list="/akousmata/auditum",
                    inspect="/akousmata/auditum/{genesis_id}",
                    media="/akousmata/auditum/{genesis_id}/media/{media_id}",
                    similar="/akousmata/auditum/{genesis_id}/similar",
                ),
            ),
        )

    @router.post("/owner/exchange/offers")
    def offer(req: OfferRequest):
        preflight("file", None, None, False)
        store = AkousmataStore()
        try:
            assert_supported_contracts(REQUIRED, req.supported_contracts)
            record = load(store, req.record_id)
            validate_permission(record, req.permission_ref)
            if req.recipient_id == journal.producer_id:
                raise ValueError("Exchange requires a distinct recipient")
            return ExchangePacket(
                contract=CONTRACT,
                sender_id=journal.producer_id,
                recipient_id=req.recipient_id,
                idempotency_key=req.idempotency_key,
                supported_contracts=REQUIRED,
                required_contracts=REQUIRED,
                permission_ref=req.permission_ref,
                source_sha256=digest(record),
                record=record,
            )
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(400, str(exc)) from exc
        finally:
            store.close()

    @router.post("/owner/exchange/receive")
    def receive(packet: ExchangePacket):
        try:
            preflight("file", None, None, True)
            assert_supported_contracts(REQUIRED, packet.supported_contracts)
            assert_supported_contracts(REQUIRED, packet.required_contracts)
            assert_supported_contracts(packet.required_contracts, REQUIRED)
            if (
                packet.recipient_id != journal.producer_id
                or packet.sender_id == journal.producer_id
            ):
                raise ValueError("Exchange recipient does not match this owner")
            validate_permission(packet.record, packet.permission_ref)
            if len(canonical(packet.record).encode()) > 2 * 1024 * 1024:
                raise ValueError("Exchange source exceeds 2 MiB")
            errors = next_record_errors(packet.record)
            context = packet.record.get("extensions", {}).get(
                "earworm_listening_context"
            )
            if not errors and context is not None:
                errors.extend(listening_context_errors(context, packet.record))
            if errors:
                raise ValueError("; ".join(errors))
            if digest(packet.record) != packet.source_sha256:
                raise ValueError("Exchange source digest mismatch")
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(400, str(exc)) from exc

        fingerprint = digest(packet.model_dump())
        operation_id = "exchange_" + digest([packet.sender_id, packet.idempotency_key])
        identifier = packet.record["akousma_id"]
        receipt = dict(
            contract="oida/record-exchange-receipt/v1",
            operation_id=operation_id,
            sender_id=packet.sender_id,
            recipient_id=journal.producer_id,
            idempotency_key=packet.idempotency_key,
            source_record_ref=identifier,
            source_sha256=packet.source_sha256,
            akousma_id=identifier,
            permission_ref=packet.permission_ref,
            negotiated_contracts=REQUIRED,
            outcome="accepted",
            execution="record_transfer_only",
            new_pass=False,
        )

        def finish(store, *, recovered=False):
            if digest(store.get(identifier)) != packet.source_sha256:
                raise HTTPException(
                    409, "Canonical received record is missing or changed"
                )
            journal.record_reference(identifier, record=packet.record)
            journal.save(
                "record_exchange",
                operation_id,
                dict(fingerprint=fingerprint, phase="complete", receipt=receipt),
            )
            return dict(**receipt, replayed=recovered)

        # Serialize lazy store initialization, and refuse active retries before
        # opening another SQLite connection while its peer is committing.
        with operations.lock:
            if operation_id in operations.active:
                raise HTTPException(
                    409, "Exchange is active; inspect its operation receipt"
                )
            store = AkousmataStore()
        try:
            with operations.lock:
                previous = journal.get("record_exchange", operation_id)
                operation = journal.get("operation", operation_id)
                if previous:
                    if previous["fingerprint"] != fingerprint:
                        raise HTTPException(
                            409,
                            "Idempotency key is bound to different content or permission",
                        )
                    if previous["phase"] == "complete":
                        if digest(store.get(identifier)) != packet.source_sha256:
                            raise HTTPException(
                                409,
                                "Canonical received record changed after acceptance",
                            )
                        # Repair a crash between the accepted receipt and operation completion.
                        if operation_id not in operations.active and (
                            not operation
                            or operation["status"] != "complete"
                            or operation.get("akousma_id") != identifier
                        ):
                            operations.save(
                                operation_id, "complete", akousma_id=identifier
                            )
                        return dict(**previous["receipt"], replayed=True)
                    if (
                        operation_id not in operations.active
                        and previous["phase"] == "committing"
                        and operation
                        and operation["status"] not in ("cancelled", "refused")
                        and store.get(identifier) is not None
                    ):
                        result = finish(store, recovered=True)
                        operations.save(operation_id, "complete", akousma_id=identifier)
                        return result
                if operation:
                    raise HTTPException(
                        409, "Exchange already reserved; inspect its operation receipt"
                    )

            def accept():
                existing = store.get(identifier)
                if existing is not None and canonical(existing) != canonical(
                    packet.record
                ):
                    raise HTTPException(
                        409,
                        "Source identity collides with a different canonical record",
                    )
                journal.save(
                    "record_exchange",
                    operation_id,
                    dict(fingerprint=fingerprint, phase="prepared"),
                )
                preflight("file", None, None, True)
                checkpoint(seal=True)
                journal.save(
                    "record_exchange",
                    operation_id,
                    dict(fingerprint=fingerprint, phase="committing"),
                )
                if existing is None:
                    store.put(packet.record)
                return finish(store)

            return operations.run(operation_id, accept)
        finally:
            store.close()

    @router.post("/owner/exchange/auditum-offer")
    def auditum_offer(req: AuditumOfferRequest):
        from akousma.auditum_bridge import canonical_legacy_sha256
        from .listening_bundles import export_projection

        preflight("file", None, None, False)
        try:
            with AkousmataStore() as store, store.write_transaction():
                if not req.permission_ref.strip():
                    raise ValueError("Explicit transfer permission is required")
                if req.recipient_id == journal.producer_id:
                    raise ValueError("Exchange requires a distinct recipient")
                record = store.get(req.record_id)
                if record is None or store.forgotten(req.record_id):
                    raise ValueError(f"Record {req.record_id!r} is missing or forgotten")
                if record.get("provenance", {}).get("consent_status") == "restricted":
                    raise ValueError(
                        "A nonrestricted source and explicit transfer permission are required"
                    )
                if req.media_release_audience not in (None, req.recipient_id):
                    raise ValueError("Media audience must match the exchange recipient")
                exported = export_projection(
                    store,
                    req.record_id,
                    projection=req.projection,
                    include_audio=req.include_audio,
                    media_release_audience=req.recipient_id,
                    media_release_authority=req.media_release_authority,
                    media_release_basis=req.media_release_basis,
                    covenant_store=covenant_store,
                )
                raw_bytes = exported["archive_bytes"]
                packet = AuditumExchangePacket(
                    contract=AUDITUM_EXCHANGE_CONTRACT,
                    sender_id=journal.producer_id,
                    recipient_id=req.recipient_id,
                    idempotency_key=req.idempotency_key,
                    permission_ref=req.permission_ref,
                    projection=exported["projection"],
                    genesis_id=exported["genesis_id"],
                    source_akousma_id=req.record_id,
                    source_sha256=canonical_legacy_sha256(record),
                    archive_sha256=exported["sha256"],
                    archive_base64=base64.b64encode(raw_bytes).decode("ascii"),
                    covenant_content_included=False,
                )
                candidate = AuditumCandidate(raw_bytes)
                preflight("file", None, None, False, auditum_candidate=candidate)
                _verify_exchange_source(packet, candidate)
                return packet
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.post("/owner/exchange/auditum-receive")
    def auditum_receive(packet: AuditumExchangePacket):
        from akousmata_app.auditum_io import MAX_AUDITUM_IMPORT_BYTES, import_auditum

        try:
            preflight("file", None, None, True)
            if (
                packet.recipient_id != journal.producer_id
                or packet.sender_id == journal.producer_id
            ):
                raise ValueError("Exchange recipient does not match this owner")
            if not packet.permission_ref.strip():
                raise ValueError("Explicit transfer permission is required")
            if len(packet.archive_base64) > MAX_AUDITUM_IMPORT_BYTES * 4 // 3 + 4:
                raise HTTPException(413, "Auditum exchange payload exceeds size limit")
            raw_bytes = base64.b64decode(packet.archive_base64, validate=True)
            if len(raw_bytes) > MAX_AUDITUM_IMPORT_BYTES:
                raise HTTPException(413, "Auditum exchange payload exceeds size limit")
            if hashlib.sha256(raw_bytes).hexdigest() != packet.archive_sha256:
                raise ValueError("Auditum archive digest mismatch")
            candidate = AuditumCandidate(raw_bytes)
            preflight("file", None, None, True, auditum_candidate=candidate)
            _verify_exchange_source(packet, candidate)
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(400, str(exc)) from exc

        fingerprint = digest(packet.model_dump())
        operation_id = "aexch_" + digest([packet.sender_id, packet.idempotency_key])
        receipt = dict(
            contract="oida/auditum-exchange-receipt/v1",
            operation_id=operation_id,
            sender_id=packet.sender_id,
            recipient_id=journal.producer_id,
            idempotency_key=packet.idempotency_key,
            source_record_ref=packet.source_akousma_id,
            source_digest_basis="sfl_profile_and_genesis_declarations",
            sender_authenticated=False,
            source_record_recomputed=False,
            source_sha256=packet.source_sha256,
            genesis_id=packet.genesis_id,
            archive_sha256=packet.archive_sha256,
            projection=packet.projection,
            permission_ref=packet.permission_ref,
            covenant_content_included=False,
            outcome="accepted",
            execution="auditum_projection_transfer_only",
            new_pass=False,
        )

        store = AkousmataStore()
        try:
            def finish(*, replayed, completed=None):
                # Serialize verification and journal settlement with store writers.
                with store.conn:
                    store.conn.execute("BEGIN IMMEDIATE")
                    try:
                        summary, *_ = store.verified_auditum(packet.genesis_id)
                    except (KeyError, ValueError, OSError) as exc:
                        raise HTTPException(409, "Exchange archive forgotten, missing or invalid") from exc
                    if (
                        summary["archive_sha256"] != packet.archive_sha256
                        or summary["akousma_id"] != packet.source_akousma_id
                        or store.forgotten(packet.source_akousma_id)
                    ):
                        raise HTTPException(409, "Exchange archive changed or forgotten")
                    if completed is None:
                        journal.save(
                            "auditum_exchange", operation_id,
                            dict(fingerprint=fingerprint, phase="complete", receipt=receipt),
                        )
                    return dict(completed or receipt, replayed=replayed)

            with operations.lock:
                if operation_id in operations.active:
                    raise HTTPException(409, "Auditum exchange is active")
                previous = journal.get("auditum_exchange", operation_id)
                if previous:
                    if previous["fingerprint"] != fingerprint:
                        raise HTTPException(409, "Idempotency key is bound to different content or permission")
                    if previous["phase"] not in {"committing", "complete"}:
                        raise HTTPException(409, "Exchange was reserved without a commit")
                    return operations.reconcile_commit(
                        operation_id, lambda: finish(replayed=True, completed=previous.get("receipt"))
                    )

            def accept():
                journal.save(
                    "auditum_exchange",
                    operation_id,
                    dict(fingerprint=fingerprint, phase="prepared"),
                )
                preflight("file", None, None, True, auditum_candidate=candidate)
                checkpoint(seal=True)
                journal.save(
                    "auditum_exchange",
                    operation_id,
                    dict(fingerprint=fingerprint, phase="committing"),
                )
                try:
                    import_auditum(
                        store,
                        raw_bytes,
                        verify_signatures=False,
                        import_akousma=False,
                    )
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
                return finish(replayed=False)

            return operations.run(operation_id, accept)
        finally:
            store.close()

    return router
