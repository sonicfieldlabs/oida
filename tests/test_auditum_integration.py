"""Auditum Record integration tests inside Oída: export/import, Tier 0, and disclosure-pruned exchange."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import tempfile
import time
import urllib.request
import wave
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import akousma
import auditum
import pytest
from akousma import auditum_bridge
from fastapi.testclient import TestClient

from oida.auditum_retention import _retained_fields
from oida.listening_bundles import AUDITUM_PASSES_CONTRACT, export_auditum_passes, receive_auditum
from oida.record_exchange import AUDITUM_EXCHANGE_CONTRACT, REQUIRED
from oida.server import create_app

VECTORS_DIR = Path(__file__).resolve().parents[2] / "auditum-record" / "conformance" / "vectors"

# One silent 48 kHz Opus frame in a streaming WebM container.
_WEBM = base64.b64decode(
    "GkXfo59ChoEBQveBAULygQRC84EIQoKEd2VibUKHgQRChYECGFOAZwH/////////FUmpZpUq17GDD0"
    "JATYCETGF2ZldBhExhdmYWVK5r7a4BAAAAAAAAZNeBAXPFiAAAAAAAAAABnIEAIrWcg3VuZIiBAIaG"
    "QV9PUFVTVqqDYy6gVruEBMS0AIOBAiPjg4QBMS0A4ZGfgQG1iEDncAAAAAAAYmSBEGOik09wdXNIZW"
    "FkAQE4AYC7AAAAAAAfQ7Z1oeeBAKOHgQAAgPj//qCToYeBABUA+P/+m4EIdaKEALmmCw=="
)
_OPUS_OFFSET = _WEBM.index(b"OpusHead")
_INLINE_CAPTURE = {
    "webm_base64": base64.b64encode(_WEBM).decode(),
    "attachment": base64.urlsafe_b64encode(_WEBM).decode(),
    "packet": base64.b64encode(_WEBM[_OPUS_OFFSET:_OPUS_OFFSET + 19]).decode(),
}


def _make_wav_bytes(frames: int = 800, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(bytes((i % 251) for i in range(frames * 2)))
    return buf.getvalue()


def _covenant_dsp_record(store: akousma.AkousmataStore, *, register_covenant: bool = True) -> dict:
    # Build a v1.7-compatible record carrying:
    # - a content-withholding covenant (blocks legacy whole-record exchange)
    # - sensitive GPS location & _private_answers
    # - a >40 KiB DSP similarityVector (offloaded into features/sha256/*.json)
    import os
    from oida.covenant import CovenantStore, parse_covenant

    covenant_text = (
        "# river withholding covenant\n"
        "covenant: river-withholding/1\n\n"
        "## rules\n"
        "- do not reveal: transcript\n\n"
        "## commitments\n"
        "- keep this creek quiet\n"
    )
    parsed_cov = parse_covenant(covenant_text)
    if register_covenant and os.environ.get("OIDA_DATA_DIR"):
        CovenantStore(Path(os.environ["OIDA_DATA_DIR"])).save("river-withholding", covenant_text)
    big_vector = [round((i % 97) / 97.0, 6) for i in range(6000)]
    rec = akousma.new_akousma(
        audio={"asset_id": "cap_cov_dsp_1", "content_hash": "sha256:" + "a" * 64},
        originating_app="oida",
        origin="live-input",
        source_type="recorded",
        summary="river bank under withholding covenant",
        tags=["river", "covenant"],
        location={"lat": 6.2442, "lon": -75.5812, "label": "private-creek", "source": "gps"},
        covenant=akousma.covenant(
            "river-withholding/1",
            name="river withholding covenant",
            contract="akouo/v0.7",
            sha256_hex=parsed_cov.sha256,
            rules_applied=["do_not_reveal:transcript"],
            withheld=[{"rule": "do_not_reveal", "subject": "transcript", "count": 1}],
            commitments=1,
        ),
        listening={
            "oida.signal": {
                "created_at": "2026-07-10T00:00:00Z",
                "payload": {
                    "caption": "water over stones",
                    "similarityVector": big_vector,
                    "nested": [{
                        "human_akousma_id": "private-human-id",
                        "location": {"label": "private-nested-location"},
                        "covenant": {"prose": "private-covenant-body"},
                        "transcript": "private-withheld-speech",
                    }],
                    "_private_answers": {"note": "owner-only-secret-response"},
                },
            }
        },
    )
    rec["provenance"]["consent_status"] = "owned"
    store.put(rec)
    return rec


def test_disclosure_pruned_auditum_exchange_for_covenant_and_large_dsp(tmp_path, monkeypatch):
    sender_runtime = tmp_path / "sender-runtime"
    sender_store_dir = tmp_path / "sender-store"
    receiver_runtime = tmp_path / "receiver-runtime"
    receiver_store_dir = tmp_path / "receiver-store"

    monkeypatch.setenv("OIDA_DATA_DIR", str(sender_runtime))
    monkeypatch.setenv("AKOUSMATA_PATH", str(sender_store_dir))
    sender = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")

    with akousma.AkousmataStore(sender_store_dir) as s_store:
        source = _covenant_dsp_record(s_store)
        source_id = source["akousma_id"]
        sha_before = s_store.record_sha256(source_id)

    monkeypatch.setenv("OIDA_DATA_DIR", str(receiver_runtime))
    monkeypatch.setenv("AKOUSMATA_PATH", str(receiver_store_dir))
    receiver = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
    receiver_id = receiver.get("/owner/exchange/capabilities").json()["recipient_id"]

    # Switch back to sender context and confirm legacy whole-record exchange refuses this record.
    monkeypatch.setenv("OIDA_DATA_DIR", str(sender_runtime))
    monkeypatch.setenv("AKOUSMATA_PATH", str(sender_store_dir))
    legacy_offer = sender.post(
        "/owner/exchange/offers",
        json=dict(
            record_id=source_id,
            recipient_id=receiver_id,
            supported_contracts=REQUIRED,
            idempotency_key="legacy-blocked",
            permission_ref="owner-grant",
        ),
    )
    assert legacy_offer.status_code == 400

    # Disclosure-pruned .auditum projection exchange succeeds cleanly.
    offer_resp = sender.post(
        "/owner/exchange/auditum-offer",
        json=dict(
            record_id=source_id,
            recipient_id=receiver_id,
            idempotency_key="auditum-handoff-1",
            permission_ref="owner-projection-grant",
            projection="redacted",
            include_audio=False,
        ),
    )
    assert offer_resp.status_code == 200, offer_resp.text
    packet = offer_resp.json()
    assert packet["contract"] == AUDITUM_EXCHANGE_CONTRACT
    assert packet["projection"] == "redacted"
    assert packet["covenant_content_included"] is False
    assert packet["source_akousma_id"] == source_id

    raw_archive = base64.b64decode(packet["archive_base64"])
    assert hashlib.sha256(raw_archive).hexdigest() == packet["archive_sha256"]

    # Verify archive structure: valid auditum/1, private disclosures and unapproved raw features stripped.
    archive_file = tmp_path / "exchange.auditum"
    archive_file.write_bytes(raw_archive)
    report = auditum.verify(archive_file, verify_signatures=False)
    assert report.ok, report.errors

    container = auditum.load_container(archive_file)
    assert container.manifest["projection"] == "redacted"
    assert not any(p.startswith("features/sha256/") for p in container.manifest["entries"])
    # Ensure no sensitive disclosure strings leaked anywhere in manifest or payloads.
    combined_text = container.manifest_raw.decode("utf-8", errors="replace") + "\n".join(
        blob.decode("utf-8", errors="replace")
        for path, blob in container.payloads.items()
        if not path.startswith("features/")
    )
    for forbidden in (
        "6.2442", "-75.5812", "private-creek", "owner-only-secret-response",
        "private-human-id", "private-nested-location", "private-covenant-body", "private-withheld-speech",
    ):
        assert forbidden not in combined_text

    # Confirm sender canonical record stayed untouched.
    with akousma.AkousmataStore(sender_store_dir) as s_store:
        assert s_store.record_sha256(source_id) == sha_before

    # Receive on receiver instance, verify idempotency replay and conflict guard.
    monkeypatch.setenv("OIDA_DATA_DIR", str(receiver_runtime))
    monkeypatch.setenv("AKOUSMATA_PATH", str(receiver_store_dir))
    assert packet["source_sha256"] == sha_before
    mismatch = receiver.post(
        "/owner/exchange/auditum-receive", json={**packet, "source_sha256": "0" * 64}
    )
    assert mismatch.status_code == 400 and "source digest" in mismatch.text
    recv_resp = receiver.post("/owner/exchange/auditum-receive", json=packet)
    assert recv_resp.status_code == 200, recv_resp.text
    receipt = recv_resp.json()
    assert receipt["outcome"] == "accepted"
    assert receipt["replayed"] is False
    assert receipt["genesis_id"] == packet["genesis_id"]
    assert receipt["covenant_content_included"] is False

    # Replay returns replayed=True; mismatched permission_ref returns 409.
    replay = receiver.post("/owner/exchange/auditum-receive", json=packet)
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    conflict = receiver.post(
        "/owner/exchange/auditum-receive",
        json={**packet, "permission_ref": "different-grant"},
    )
    assert conflict.status_code == 409

    # Indexed in receiver store without fabricating a canonical akousma row.
    with akousma.AkousmataStore(receiver_store_dir) as r_store:
        indexed = r_store.get_auditum(packet["genesis_id"])
        assert indexed is not None
        assert indexed["akousma_id"] == source_id
        assert indexed["projection"] == "redacted"
        r_store.forget_auditum(packet["genesis_id"])
    assert receiver.post("/owner/exchange/auditum-receive", json=packet).status_code == 409
    assert receiver.get("/operations/" + receipt["operation_id"]).json()["status"] == "complete"

    # Monotonic forgetting on a third receiver refuses resurrection.
    fgt_runtime = tmp_path / "fgt-runtime"
    fgt_store_dir = tmp_path / "fgt-store"
    monkeypatch.setenv("OIDA_DATA_DIR", str(fgt_runtime))
    monkeypatch.setenv("AKOUSMATA_PATH", str(fgt_store_dir))
    fgt_receiver = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
    fgt_id = fgt_receiver.get("/owner/exchange/capabilities").json()["recipient_id"]

    with akousma.AkousmataStore(fgt_store_dir) as f_store:
        f_store.put(source)
        f_store.forget_with_receipt(source_id, actor="owner", reason="withdrawn")

    monkeypatch.setenv("OIDA_DATA_DIR", str(sender_runtime))
    monkeypatch.setenv("AKOUSMATA_PATH", str(sender_store_dir))
    fgt_packet = sender.post(
        "/owner/exchange/auditum-offer",
        json=dict(
            record_id=source_id,
            recipient_id=fgt_id,
            idempotency_key="auditum-fgt-check",
            permission_ref="owner-projection-grant",
            projection="redacted",
            include_audio=False,
        ),
    ).json()

    monkeypatch.setenv("OIDA_DATA_DIR", str(fgt_runtime))
    monkeypatch.setenv("AKOUSMATA_PATH", str(fgt_store_dir))
    refused = fgt_receiver.post("/owner/exchange/auditum-receive", json=fgt_packet)
    assert refused.status_code == 400
    assert "forgetting" in refused.text.lower()


def test_spectral_retention_blocks_audio_on_auditum_export_and_playback(tmp_path, monkeypatch):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("OIDA_DATA_DIR", str(tmp_path / "runtime"))
    wav = _make_wav_bytes()
    with akousma.AkousmataStore(tmp_path / "store") as store:
        uri = store.put_audio(wav, ext="wav")
        rec = akousma.new_akousma(
            audio={"asset_id": "spec_audio_1", "uri": uri},
            originating_app="oida",
            origin="live-input",
            summary="spectral-protected clip",
            extensions={"oida.spectral": {"bundle_id": "spec_bundle_oida"}},
        )
        rec["provenance"]["consent_status"] = "owned"
        store.put(rec)
        rid = rec["akousma_id"]

    client = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
    # Authorization-aware /akousmata/audio/{id} still blocks playback without grant.
    assert client.get(f"/akousmata/audio/{rid}").status_code == 404
    # /akousmata/auditum/export with include_audio=True fails closed without grant.
    denied = client.post(
        "/akousmata/auditum/export",
        json={"akousma_id": rid, "projection": "full", "include_audio": True, "media_release_audience": "public"},
    )
    assert denied.status_code == 400
    assert "Spectral-retained" in denied.text
    # Cross-boundary full cannot retain or silently strip the private URI.
    full = client.post(
        "/akousmata/auditum/export",
        json={"akousma_id": rid, "projection": "full", "include_audio": False},
    )
    assert full.status_code == 400, full.text
    ok = client.post(
        "/akousmata/auditum/export",
        json={"akousma_id": rid, "projection": "redacted", "include_audio": False},
    )
    assert ok.status_code == 200, ok.text


def test_auditum_passes_helper_and_external_tier0_import_via_oida(tmp_path, monkeypatch):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("OIDA_DATA_DIR", str(tmp_path / "runtime"))
    cached = json.loads(
        (Path(__file__).parent / "fixtures/sources/cached-listening.json").read_text()
    )
    cached["provenance"]["consent_status"] = "owned"
    with akousma.AkousmataStore(tmp_path / "store") as store:
        store.put(cached)
        selected = {
            "record_ref": cached["akousma_id"],
            "listening_ref": cached["auditum"]["listenings"][0]["listening_id"],
        }
        res = export_auditum_passes(store, [selected], projection="redacted", include_audio=False)
        assert res["contract"] == AUDITUM_PASSES_CONTRACT
        assert res["execution"] == "not_requested"
        assert res["projection_owner"] == "akousmata"
        assert len(res["archives"]) == 1
        raw_pass_archive = base64.b64decode(res["archives"][0]["archive_base64"])
        with tempfile.TemporaryDirectory() as check_dir:
            p = Path(check_dir) / "pass.auditum"
            p.write_bytes(raw_pass_archive)
            assert auditum.verify(p, verify_signatures=False).ok

    client = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
    # Route-level pass export works too.
    http_pass = client.post(
        "/akousmata/auditum/export",
        json={"selections": [selected], "projection": "redacted", "include_audio": False},
    )
    assert http_pass.status_code == 200, http_pass.text
    assert http_pass.json()["contract"] == AUDITUM_PASSES_CONTRACT

    # Import external third-party Tier 0 .auditum archives via Oída's /akousmata/auditum/import.
    if not VECTORS_DIR.is_dir():
        pytest.skip("auditum-record conformance vectors not present")

    bare_bytes = (VECTORS_DIR / "pos-01-minimal-tier0-bare.auditum").read_bytes()
    birdnet_bytes = (VECTORS_DIR / "pos-02-bioacoustics-audiomoth-birdnet-redacted.auditum").read_bytes()
    refusal_bytes = (VECTORS_DIR / "pos-04-decision-only-refusal.auditum").read_bytes()

    # JSON base64 import
    r1 = client.post(
        "/akousmata/auditum/import",
        json={"archive_base64": base64.b64encode(bare_bytes).decode("ascii")},
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["is_sfl_akousma"] is False
    assert r1.json()["akousma_id"] is None

    # Raw binary import
    r2 = client.post(
        "/akousmata/auditum/import",
        content=birdnet_bytes,
        headers={"Content-Type": "application/vnd.auditum+zip"},
    )
    assert r2.status_code == 200, r2.text
    birdnet_gid = r2.json()["genesis_id"]
    assert r2.json()["is_sfl_akousma"] is False

    # Python helper import
    with akousma.AkousmataStore(tmp_path / "store") as store:
        r3 = receive_auditum(store, refusal_bytes)
        assert r3["imported"] is True
        assert r3["is_sfl_akousma"] is False

    # List & inspect via Oída routes
    listed = client.get("/akousmata/auditum", params={"is_sfl_akousma": "false"}).json()
    assert listed["total"] == 3

    inspected = client.get(f"/akousmata/auditum/{birdnet_gid}").json()
    assert inspected["genesis_id"] == birdnet_gid
    assert inspected["projection"] == "redacted"
    assert inspected["is_sfl_akousma"] is False

    # Negative conformance vector fails closed with 400.
    bad = client.post(
        "/akousmata/auditum/import",
        content=(VECTORS_DIR / "neg-09-packed-ephemeral-local.auditum").read_bytes(),
        headers={"Content-Type": "application/vnd.auditum+zip"},
    )
    assert bad.status_code == 400


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("OIDA_DATA_DIR", str(tmp_path / "runtime"))
    return TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")


def test_downloads_are_nonlocal_and_strict(owner, tmp_path):
    with akousma.AkousmataStore() as store:
        rid = _covenant_dsp_record(store)["akousma_id"]
    path = "/akousmata/auditum/export"
    for fields in (
        {"include_audio": "false"}, {"include_audio": 0}, {"include_audio": None},
        {"strip_audiences": "public"}, {"local_only": True}, {"media_release_audience": "owner_local"},
        {"projection": "full", "strip_audiences": []}, {"selections": []},
    ):
        assert owner.post(path, json={"akousma_id": rid, **fields}).status_code == 400
    for projection in ("thin", "unknown"):
        for response in (
            owner.post(path, json={"akousma_id": rid, "projection": projection}),
            owner.get("/akousmata/auditum", params={"projection": projection}),
        ):
            assert response.status_code == 400
            assert response.json()["detail"] == "projection must be one of full, redacted, absent"
    for projection in ("redacted", "absent"):
        response = owner.post(path, json={
            "akousma_id": rid, "projection": projection, "strip_audiences": [],
        })
        assert response.status_code == 200, response.text
        archive = tmp_path / "public.auditum"
        archive.write_bytes(base64.b64decode(response.json()["archive_base64"]))
        data = auditum.load_container(archive)
        all_bytes = data.manifest_raw + b"".join(data.payloads.values())
        assert b"private-" not in all_bytes and b"owner-only-secret-response" not in all_bytes
        assert not any(p.startswith("disclosures/") for p in data.payloads)

    for option in ("verify_signatures", "import_akousma"):
        res = owner.post("/akousmata/auditum/import", json={"archive_base64": "YQ==", option: "false"})
        assert res.status_code == 400 and "boolean" in res.text


def test_bounded_before_json_parsing(owner, monkeypatch):
    monkeypatch.setattr("oida.server._auditum_wire_limit", lambda path, content_type: 12)
    for path in ("/akousmata/auditum/import", "/owner/exchange/auditum-receive"):
        for content in (b'{"x":NaN}    ', iter([b'{"x":', b'NaN}    '])):
            res = owner.post(path, content=content, headers={"Content-Type": "application/json"})
            assert res.status_code == 413, res.text


@pytest.mark.parametrize("incognito", [True, False])
def test_direct_import_respects_active_retention(owner, tmp_path, incognito):
    with akousma.AkousmataStore(tmp_path / "source") as source:
        rid = source.put(akousma.new_akousma(audio={"asset_id": "one"}, originating_app="oida"))
        raw = source.export_record_as_auditum(rid)
    if incognito:
        assert owner.post("/background/config", json={"updates": {"incognito": True}}).is_success
    else:
        assert owner.put(
            "/covenant", json=dict(name="gate", text="- do not retain: memory", activate=True)
        ).is_success
    for admit in (False, True):
        res = owner.post("/akousmata/auditum/import", json={
            "archive_base64": base64.b64encode(raw).decode(), "import_akousma": admit,
        })
        assert res.status_code == 423, res.text
    with akousma.AkousmataStore() as store:
        assert store.get(rid) is None and not store.list_auditums()


def test_import_and_search_effective_records_and_relations(owner, tmp_path):
    local = tmp_path / "recipient.wav"
    local.write_bytes(_make_wav_bytes())
    with akousma.AkousmataStore(tmp_path / "source") as source, akousma.AkousmataStore() as target:
        rid = source.put(akousma.new_akousma(
            audio={"asset_id": "one", "uri": local.as_uri()}, originating_app="oida", summary="old-summary",
        ))
        other = target.put(akousma.new_akousma(audio={"asset_id": "two"}, originating_app="oida"))
        source.append_overlay(rid, kind="summary_rename", payload={"summary": "folded-name"})
        source.append_overlay(rid, kind="relation", payload={"relation": akousma.relation("compares_with", other)})
        raw = source.export_record_as_auditum(rid, include_audio=False)
        unsafe = target.put(akousma.new_akousma(
            audio={"asset_id": "three", "uri": str(local)}, originating_app="oida",
        ))
    res = owner.post("/akousmata/auditum/import?import_akousma=true", content=raw,
                     headers={"Content-Type": "application/vnd.auditum+zip"})
    assert res.status_code == 200, res.text
    for key in (rid, unsafe):
        assert owner.get(f"/akousmata/audio/{key}").status_code == 404
    found = owner.get("/akousmata/records", params={"text": "folded-name", "limit": 1}).json()
    assert [r["akousma_id"] for r in found["records"]] == [rid]
    assert not owner.get("/akousmata/records?text=old-summary").json()["records"]
    for key, direction in ((rid, "outgoing"), (other, "incoming")):
        assert owner.get(f"/akousmata/records/{key}").json()["related"][0]["direction"] == direction


def test_interrupted_exchange_requires_exact_live_archive(owner, tmp_path, monkeypatch):
    from oida.owner_journal import OwnerJournal

    with akousma.AkousmataStore() as store:
        rid = _covenant_dsp_record(store)["akousma_id"]
    monkeypatch.setenv("OIDA_DATA_DIR", str(tmp_path / "receiver-runtime"))
    receiver = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1", raise_server_exceptions=False)
    recipient = receiver.get("/owner/exchange/capabilities").json()["recipient_id"]
    offer = dict(record_id=rid, recipient_id=recipient, idempotency_key="recover", permission_ref="owner")
    path = "/owner/exchange/auditum-offer"
    assert owner.post(path, json=dict(offer, media_release_audience="elsewhere")).status_code == 400
    packet = owner.post(path, json=offer).json()
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "recipient-store"))
    save = OwnerJournal.save

    def interrupted(self, kind, subject, payload):
        if kind == "auditum_exchange" and payload["phase"] == "complete":
            raise OSError("journal unavailable")
        return save(self, kind, subject, payload)

    path = "/owner/exchange/auditum-receive"
    with monkeypatch.context() as patch:
        patch.setattr(OwnerJournal, "save", interrupted)
        assert receiver.post(path, json=packet).status_code == 500
    with akousma.AkousmataStore() as store:
        item = store.get_auditum(packet["genesis_id"])
        archive = store.root / item["archive_path"]
        data = archive.read_bytes()
        archive.write_bytes(b"damaged")
        assert receiver.post(path, json=packet).status_code == 409
        archive.write_bytes(data)
    recovered = receiver.post(path, json=packet)
    assert recovered.status_code == 200, recovered.text
    result = recovered.json()
    assert result["replayed"] and not result["sender_authenticated"] and not result["source_record_recomputed"]
    assert receiver.get("/operations/" + result["operation_id"]).json()["status"] == "complete"


def test_exchange_requires_sfl_profile_even_with_logical_alias(owner, tmp_path):
    rid = "akm_external"
    directory = tmp_path / "external"
    _, manifest, gid = auditum.init_bundle(directory, subject="external", logical_ids=["urn:sfl:akousma:" + rid])
    archive = tmp_path / "external.auditum"
    auditum.pack(directory, archive)
    raw = archive.read_bytes()
    packet = dict(
        contract=AUDITUM_EXCHANGE_CONTRACT, sender_id="remote", idempotency_key="tier0",
        recipient_id=owner.get("/owner/exchange/capabilities").json()["recipient_id"],
        permission_ref="transfer", projection=manifest["projection"], genesis_id=gid,
        source_akousma_id=rid, source_sha256="0" * 64, archive_sha256=hashlib.sha256(raw).hexdigest(),
        archive_base64=base64.b64encode(raw).decode(),
    )
    res = owner.post("/owner/exchange/auditum-receive", json=packet)
    assert res.status_code == 400 and "SFL genesis profile" in res.text


def test_materialized_audio_requires_a_current_verified_archive(owner, tmp_path):
    wav = _make_wav_bytes()
    with akousma.AkousmataStore(tmp_path / "source") as source:
        uri = source.put_audio(wav, ext="wav")
        rec = akousma.new_akousma(audio={"asset_id": "clip", "uri": uri}, originating_app="oida")
        rec["provenance"]["consent_status"] = "owned"
        rid = source.put(rec)
        raw = source.export_record_as_auditum(rid)
    request = {"archive_base64": base64.b64encode(raw).decode(), "import_akousma": True}
    assert owner.post("/akousmata/auditum/import", json=request).status_code == 403
    with akousma.AkousmataStore() as store:
        assert store.get(rid) is None
        store.approve_auditum_media(hashlib.sha256(raw).hexdigest(), audience="owner_local", local_snapshot=True)
    res = owner.post("/akousmata/auditum/import", json=request)
    assert res.status_code == 200, res.text
    url = f"/akousmata/audio/{rid}"
    assert owner.get(url).content == wav
    with akousma.AkousmataStore() as store:
        path = store.resolve_uri(uri)
        path.write_bytes(b"changed")
        assert owner.get(url).status_code == 404
        path.write_bytes(wav)
        assert store.forget_auditum(res.json()["genesis_id"])
        assert store.get(rid) and path.is_file()
    assert owner.get(url).status_code == 404


def test_workspace_auth_applies_to_archive_inventory_and_mutations(tmp_path, monkeypatch):
    from akousmata_app import constellations

    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("OIDA_DATA_DIR", str(tmp_path / "owner"))
    monkeypatch.setenv("OIDA_AUTH_TOKEN", "test-owner")
    monkeypatch.setenv("LISTENINGSTACK_WORKSPACE_ID", "ws_0123456789abcdef01234567")
    monkeypatch.setenv("LISTENINGSTACK_WORKSPACE_GENERATION", "test-generation")

    with akousma.AkousmataStore(tmp_path / "store") as store:
        rec = akousma.new_akousma(audio={"asset_id": "ws_clip"}, originating_app="oida", summary="bound encounter")
        rec["provenance"]["consent_status"] = "owned"
        rid = store.put(rec)
        raw = store.export_record_as_auditum(rid)
        stored = store.put_auditum(raw)
        gid = stored["genesis_id"]
    con = constellations.create("bound walk", akousma_ids=[rid])
    cid = con["id"]

    client = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1", client=("127.0.0.1", 53001))
    auth = {"Authorization": "Bearer test-owner"}
    ident = client.get("/owner/identity", headers=auth).json()
    bound = {
        **auth,
        "X-Khipu-Workspace": ident["workspace_id"],
        "X-Khipu-Generation": ident["generation"],
        "X-Khipu-Binding": ident["binding"],
    }
    stale = {**bound, "X-Khipu-Binding": "0" * 64}
    conflicting = {**bound, "X-Centaur-Workspace": "ws_other"}
    duplicate_canonical = [
        ("Authorization", "Bearer test-owner"),
        ("X-Khipu-Workspace", ident["workspace_id"]),
        ("X-Khipu-Workspace", "ws_duplicate_conflict"),
        ("X-Khipu-Generation", ident["generation"]),
        ("X-Khipu-Binding", ident["binding"]),
    ]
    duplicate_legacy = [
        ("Authorization", "Bearer test-owner"),
        ("X-Centaur-Workspace", ident["workspace_id"]),
        ("X-Centaur-Workspace", "ws_duplicate_conflict"),
        ("X-Centaur-Generation", ident["generation"]),
        ("X-Centaur-Binding", ident["binding"]),
    ]

    for method, path in (
        ("GET", "/akousmata/auditum"),
        ("GET", f"/akousmata/auditum/{gid}"),
        ("GET", f"/akousmata/auditum/{gid}/similar"),
        ("GET", "/library/api/auditum"),
        ("GET", f"/library/api/auditum/{gid}"),
        ("GET", f"/library/api/auditum/{gid}/similar"),
        ("GET", f"/library/api/constellations/{cid}/auditum-collection"),
        ("POST", "/akousmata/auditum/export"),
        ("POST", "/akousmata/auditum/import"),
        ("POST", "/library/api/auditum/import"),
        ("POST", "/owner/exchange/auditum-offer"),
        ("POST", "/owner/exchange/auditum-receive"),
    ):
        assert client.request(method, path).status_code == 401
        assert client.request(method, path, headers=auth).status_code == 409
        assert client.request(method, path, headers=stale).status_code == 409
        assert client.request(method, path, headers=conflicting).status_code == 409
        assert client.request(method, path, headers=duplicate_canonical).status_code == 409
        assert client.request(method, path, headers=duplicate_legacy).status_code == 409

    assert client.get("/akousmata/auditum", headers=bound).status_code == 200
    assert client.get(f"/akousmata/auditum/{gid}/similar", headers=bound).status_code == 200
    assert client.get(f"/library/api/auditum/{gid}/similar", headers=bound).status_code == 200
    assert client.get(f"/library/api/constellations/{cid}/auditum-collection", headers=bound).status_code == 200

    # Any workspace header supplied on mounted library read routes (e.g. constellations, tags)
    # must validate strictly across all three header families (X-Khipu-*, X-Telar-*, X-Centaur-*).
    for prefix in ("X-Khipu", "X-Telar", "X-Centaur"):
        family_valid = [
            ("Authorization", "Bearer test-owner"),
            (f"{prefix}-Workspace", ident["workspace_id"]),
            (f"{prefix}-Generation", ident["generation"]),
            (f"{prefix}-Binding", ident["binding"]),
        ]
        family_dup_ws = [
            ("Authorization", "Bearer test-owner"),
            (f"{prefix}-Workspace", ident["workspace_id"]),
            (f"{prefix}-Workspace", "ws_duplicate_conflict"),
            (f"{prefix}-Generation", ident["generation"]),
            (f"{prefix}-Binding", ident["binding"]),
        ]
        family_partial = [
            ("Authorization", "Bearer test-owner"),
            (f"{prefix}-Workspace", ident["workspace_id"]),
        ]
        family_stale = [
            ("Authorization", "Bearer test-owner"),
            (f"{prefix}-Workspace", ident["workspace_id"]),
            (f"{prefix}-Generation", ident["generation"]),
            (f"{prefix}-Binding", "0" * 64),
        ]
        for lib_path in ("/library/api/constellations", "/library/api/tags"):
            assert client.get(lib_path, headers=family_dup_ws).status_code == 409, (prefix, lib_path)
            assert client.get(lib_path, headers=family_partial).status_code == 409, (prefix, lib_path)
            assert client.get(lib_path, headers=family_stale).status_code == 409, (prefix, lib_path)
            assert client.get(lib_path, headers=family_valid).status_code == 200, (prefix, lib_path)


def _owned_audio(store):
    wav = _make_wav_bytes()
    record = akousma.new_akousma(
        audio={
            "asset_id": "clip", "uri": store.put_audio(wav, ext="wav"),
            "content_hash": "sha256:" + hashlib.sha256(wav).hexdigest(),
        },
        originating_app="oida",
    )
    record["created_at"] = "2020-01-01T00:00:00Z"
    record["provenance"]["consent_status"] = "owned"
    return record


@pytest.mark.parametrize("mode", ["binary", "json", "offer"])
def test_refused_export_leaves_no_media_approval(owner, mode):
    with akousma.AkousmataStore() as store:
        rid = store.put(_owned_audio(store))
    options = dict(projection="redacted", include_audio=True, media_release_audience="research")
    if mode == "offer":
        path = "/owner/exchange/auditum-offer"
        options.update(record_id=rid, recipient_id="research", permission_ref="owner", idempotency_key="handoff")
    else:
        path = f"/akousmata/auditum/export?format={mode}"
        options.update(akousma_id=rid)

    assert owner.put("/covenant", json=dict(name="retain", text="- do not retain: raw audio", activate=True)).is_success
    refused = owner.post(path, json=options)
    assert refused.status_code == 423 and "raw-audio" in refused.text
    with akousma.AkousmataStore() as store:
        assert store.conn.execute("SELECT count(*) FROM auditum_approvals").fetchone()[0] == 0

    assert owner.put("/covenant", json=dict(name="allow", text="# Allow", activate=True)).is_success
    assert owner.post(path, json=options).is_success
    with akousma.AkousmataStore() as store:
        assert store.conn.execute("SELECT count(*) FROM auditum_approvals").fetchone()[0] == 1


def test_refused_second_pass_rolls_back_whole_export(owner):
    cached = json.loads((Path(__file__).parent / "fixtures/sources/cached-listening.json").read_text())
    selections = []
    with akousma.AkousmataStore() as store:
        for with_location in (False, True):
            record = _owned_audio(store)
            record["auditum"] = deepcopy(cached["auditum"])
            if with_location:
                record["extensions"]["capture"] = {"location_label": "retained-place"}
            selections.append({
                "record_ref": store.put(record),
                "listening_ref": record["auditum"]["listenings"][0]["listening_id"],
            })
    assert owner.put("/covenant", json=dict(name="retain", text="- do not retain: location", activate=True)).is_success
    response = owner.post("/akousmata/auditum/export", json=dict(
        selections=selections, projection="redacted", include_audio=True, media_release_audience="research",
    ))
    assert response.status_code == 423 and "location" in response.text
    with akousma.AkousmataStore() as store:
        assert store.conn.execute("SELECT count(*) FROM auditum_approvals").fetchone()[0] == 0


def test_download_and_offer_recheck_recipient_withdrawal(owner, tmp_path):
    with akousma.AkousmataStore() as store:
        record = _owned_audio(store)
        capture = {
            "wav_base64": base64.b64encode(_make_wav_bytes(384)).decode(),
            "audio_base64": base64.b64encode(_make_wav_bytes(512)).decode(),
            **_INLINE_CAPTURE,
        }
        record["extensions"]["capture"] = capture
        rid = store.put(record)
    audience = "research"
    download = "/akousmata/auditum/export"
    offer = "/owner/exchange/auditum-offer"
    export_options = dict(
        akousma_id=rid, projection="redacted", include_audio=True, media_release_audience=audience,
    )
    offer_options = dict(
        record_id=rid, projection="redacted", include_audio=True, recipient_id=audience,
        permission_ref="owner", idempotency_key="handoff",
    )
    routes = ((download, export_options), (offer, offer_options))
    archive = tmp_path / "release.auditum"

    def check_metadata():
        for route, options in routes:
            metadata = owner.post(route, json={**options, "include_audio": False})
            assert metadata.status_code == 200, metadata.text
            archive.write_bytes(base64.b64decode(metadata.json()["archive_base64"]))
            container = auditum.load_container(archive)
            assert not any(m["status"] == "embedded" for m in container.manifest["media"])
            contents = container.manifest_raw + b"".join(container.payloads.values())
            for key, encoded in capture.items():
                assert key.encode() not in contents and encoded.encode() not in contents
                assert base64.urlsafe_b64decode(encoded) not in contents

    check_metadata()
    for route, options in routes:
        before = owner.post(route, json=options)
        assert before.status_code == 200, before.text
        archive.write_bytes(base64.b64decode(before.json()["archive_base64"]))
        container = auditum.load_container(archive)
        manifest = container.manifest
        assert manifest["media"][0]["status"] == "embedded"
        assert all(encoded.encode() not in b"".join(container.payloads.values()) for encoded in capture.values())
    bundle = tmp_path / "release"
    auditum.unpack(archive, bundle)
    headers = {"Content-Type": "application/vnd.auditum+zip"}
    assert owner.post("/akousmata/auditum/import", headers=headers, content=archive.read_bytes()).is_success
    auditum.append_layer(bundle, {
        "kind": "governance", "subtype": "media_release", "authority": "steward",
        "media_releases": [{
            "genesis_id": manifest["genesis_id"], "media_sha256": manifest["media"][0]["sha256"],
            "audience": audience, "authorized_by": "steward", "basis": "withdrawn", "revoked": True,
        }],
    }, created_at="2020-01-02T00:00:00Z")
    withdrawal = auditum.pack(bundle, tmp_path / "withdrawal.auditum").read_bytes()
    response = owner.post("/akousmata/auditum/import", headers=headers, content=withdrawal)
    assert response.status_code == 200, response.text
    for route, options in routes:
        denied = owner.post(route, json=options)
        assert denied.status_code == 400 and "revoked" in denied.text
    assert owner.post(offer, json={**offer_options, "recipient_id": "another-recipient"}).is_success
    assert owner.put("/covenant", json=dict(
        name="retain", text="- do not retain: raw audio", activate=True,
    )).is_success
    check_metadata()
    with akousma.AkousmataStore() as store:
        assert store.get(rid)["extensions"]["capture"] == capture


@pytest.mark.parametrize(("rule", "field"), [("location", "location_label"), ("raw audio", "embedded")])
def test_active_covenant_screens_generated_offer_at_both_owners(owner, tmp_path, monkeypatch, rule, field):
    recipient = owner.get("/owner/exchange/capabilities").json()["recipient_id"]
    with monkeypatch.context() as sender_env:
        sender_env.setenv("OIDA_DATA_DIR", str(tmp_path / "sender-runtime"))
        sender_env.setenv("AKOUSMATA_PATH", str(tmp_path / "sender-store"))
        sender = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
        with akousma.AkousmataStore() as store:
            record = _owned_audio(store)
            if field == "location_label":
                record["extensions"]["capture"] = {field: "retained-place"}
            rid = store.put(record)
        options = dict(
            record_id=rid, recipient_id=recipient, permission_ref="owner", idempotency_key="handoff",
            projection="redacted", include_audio=field == "embedded",
        )
        packet = sender.post("/owner/exchange/auditum-offer", json=options)
        assert packet.status_code == 200, packet.text
        policy = dict(name="retain", text=f"- do not retain: {rule}", activate=True)
        assert sender.put("/covenant", json=policy).is_success
        refused = sender.post("/owner/exchange/auditum-offer", json=options)
        assert refused.status_code == 423 and rule.replace(" ", "-") in refused.text
    assert owner.put("/covenant", json=policy).is_success
    denied = owner.post("/owner/exchange/auditum-receive", json=packet.json())
    assert denied.status_code == 423 and rule.replace(" ", "-") in denied.text
    with akousma.AkousmataStore() as store:
        assert not store.list_auditums() and store.get(rid) is None


def _legacy_attachment(tmp_path, raw, field):
    # An independent producer can include inline fields without declaring media.
    origin = tmp_path / "origin.auditum"
    origin.write_bytes(raw)
    bundle = auditum.unpack(origin, tmp_path / "legacy")
    encoded = _INLINE_CAPTURE.get(field, base64.b64encode(b"private clip").decode())
    auditum.append_layer(bundle, {
        "kind": "org.example.capture/attachment",
        "ext": {"org.example.capture/1": {"extensions": {"capture": {field: encoded}}}},
    })
    return auditum.pack(bundle, tmp_path / "legacy.auditum").read_bytes()


@pytest.mark.parametrize("field", _INLINE_CAPTURE)
def test_offer_rechecks_final_projection_for_inline_media(owner, tmp_path, monkeypatch, field):
    from oida import listening_bundles

    with akousma.AkousmataStore() as store:
        rid = store.put(_owned_audio(store))
    export = listening_bundles.export_projection

    def legacy_export(*args, **kwargs):
        result = export(*args, **kwargs)
        raw = _legacy_attachment(tmp_path, result["archive_bytes"], field)
        return {**result, "archive_bytes": raw, "sha256": hashlib.sha256(raw).hexdigest()}

    monkeypatch.setattr(listening_bundles, "export_projection", legacy_export)
    assert owner.put("/covenant", json=dict(
        name="retain", text="- do not retain: raw audio", activate=True,
    )).is_success
    response = owner.post("/owner/exchange/auditum-offer", json=dict(
        record_id=rid, recipient_id="research", permission_ref="owner", idempotency_key="handoff",
        projection="redacted", include_audio=False,
    ))
    assert response.status_code == 423 and "raw-audio" in response.text
    with akousma.AkousmataStore() as store:
        assert not store.list_auditums()


def _receive_candidate(owner, source, rid, raw, mode):
    from akousma.auditum_bridge import auditum_summary_for_index

    encoded = base64.b64encode(raw).decode()
    if mode == "navigator":
        client = TestClient(owner.app, base_url="http://127.0.0.1", client=("127.0.0.1", 53001))
        return client.post("/library/api/auditum/import", json={"archive_base64": encoded})
    if mode == "exchange":
        summary = auditum_summary_for_index(raw)
        return owner.post("/owner/exchange/auditum-receive", json=dict(
            contract=AUDITUM_EXCHANGE_CONTRACT, sender_id="sender", idempotency_key="retained",
            recipient_id=owner.get("/owner/exchange/capabilities").json()["recipient_id"],
            permission_ref="transfer", projection=summary["projection"], genesis_id=summary["genesis_id"],
            source_akousma_id=rid, source_sha256=source.record_sha256(rid),
            archive_sha256=summary["archive_sha256"], archive_base64=encoded,
        ))
    return owner.post("/akousmata/auditum/import", json={
        "archive_base64": encoded, "import_akousma": mode == "canonical",
    })


@pytest.mark.parametrize("mode", ["archive", "canonical", "navigator", "exchange"])
@pytest.mark.parametrize(("rule", "case"), [
    ("raw audio", "embedded"),
    ("raw audio", "wav_base64"),
    ("raw audio", "audio_base64"),
    *(("raw audio", field) for field in _INLINE_CAPTURE),
    ("raw audio", "offloaded"),
    ("location", "location_label"),
    ("location", "canonical"),
    ("location", "disclosure"),
    ("location", "nested"),
    ("location", "split"),
    ("location", "overlay"),
])
def test_active_covenant_rejects_retained_content_before_admission(owner, tmp_path, mode, rule, case):
    recipient = owner.get("/owner/exchange/capabilities").json()["recipient_id"]
    assert owner.put("/covenant", json=dict(
        name="retention", text=f"- do not retain: {rule}", activate=True,
    )).is_success
    with akousma.AkousmataStore(tmp_path / "sender") as source:
        record = akousma.new_akousma(audio={"asset_id": "clip"}, originating_app="oida")
        if case == "embedded":
            record = _owned_audio(source)
        elif case == "location_label":
            record["extensions"] = {"capture": {"location_label": "retained-place"}}
        elif case == "offloaded":
            record["extensions"] = {"capture": {"samples": [0.234] * 7200}}
        elif case == "split":
            record["extensions"] = {"capture": {"key": "location", "value": "retained-place"}}
        elif case == "canonical":
            record["extensions"] = {"capture": {"gps": {"latitude": 4.5, "longitude": -75.1}}}
        elif case == "disclosure":
            record["location"] = {"lat": 4.5, "lon": -75.1, "source": "gps"}
        elif case == "nested":
            record["extensions"] = {"capture": [{"location": {"label": "retained-place"}}]}
        rid = source.put(record)
        if case == "overlay":
            source.append_overlay(rid, kind="annotation", payload={
                "akousmata_curation": {"location_set": {"label": "retained-place"}},
            })
            source.append_overlay(rid, kind="annotation", payload={"akousmata_curation": {"location_cleared": True}})
            assert "location" not in source.effective_record(rid)
        if mode == "exchange" and case == "embedded":
            raw = source.export_record_as_auditum(
                rid, target_projection="redacted", local_only=False, media_release_audience=recipient,
            )
        elif case == "offloaded":
            # Older producers offloaded sample arrays before separating inline
            # audio. Reproduce that layout only during fixture generation.
            with patch.object(auditum_bridge, "_split_inline_audio", lambda value: (deepcopy(value), [])):
                archive = source.export_record_as_auditum(rid, tmp_path / "samples.auditum")
            assert any(path.startswith("features/") for path in auditum.load_container(archive).payloads)
            raw = archive.read_bytes()
            assert auditum_bridge.auditum_to_akousma(raw, verify_legacy_digest=True) == record
        else:
            raw = source.export_record_as_auditum(rid)
        if case in {"wav_base64", "audio_base64"} or case in _INLINE_CAPTURE:
            raw = _legacy_attachment(tmp_path, raw, case)
        if mode == "canonical" and case == "embedded":
            with akousma.AkousmataStore() as host:
                host.approve_auditum_media(hashlib.sha256(raw).hexdigest(), audience="owner_local", local_snapshot=True)
        result = _receive_candidate(owner, source, rid, raw, mode)
        assert result.status_code == 423, result.text
        assert rule.replace(" ", "-") in result.text
    with akousma.AkousmataStore() as host:
        assert not host.list_auditums() and host.get(rid) is None
        assert not host.list_overlays(rid) and not list(host.auditum_dir.rglob("*.auditum"))
        assert not list(host.objects_dir.rglob("*.wav"))


@pytest.mark.parametrize(("target", "fields"), [
    ("raw-audio", (
        "wav_base64", "audio_base64", "flacBase64", "mp3_base64", "ogg_base64", "opus_base64",
        "pcm_base64", "raw_audio", "audio_bytes", "audio_data", "pcm", "capture.aiff-b64", "m4aBytes",
        "aac_base64", "pcm_s16le_bytes", "webmBase64", "webm_base64", "weba_payload",
    )),
    ("location", (
        "location_label", "location_precision", "place", "place_name", "geo", "geoHash", "geolocation",
        "gps", "lat", "lon", "latitude", "longitude", "coordinates", "capture.locationLabel",
    )),
])
def test_retention_aliases_in_fields_overlays_and_disclosure_paths(target, fields):
    for field in fields:
        for item in (
            {field: "retained"}, {"key": field, "value": "retained"},
            {"namespace": field, "value": "retained"}, {"path": ["capture", field], "value": "retained"},
        ):
            targets = set()
            _retained_fields(item, targets)
            assert targets == {target}, item


def test_retention_ignores_empty_markers_and_detects_inline_uris():
    targets = set()
    _retained_fields({
        "location_cleared": True, "location_label": None, "category": "location",
        "audio_metadata": {"container": "webm", "codec": "opus"},
        "audio_content_hash": hashlib.sha256(_WEBM).hexdigest(),
        "image": base64.b64encode(b"RIFF0123WEBP" + bytes(32)).decode(),
    }, targets)
    assert not targets
    _retained_fields({"text": "clip: DATA:AUDIO/ogg;base64,YXVkaW8="}, targets)
    assert targets == {"raw-audio"}


@pytest.mark.parametrize("payload", [
    b"clip: DATA:AUDIO/ogg;base64,YXVkaW8=",
    b"clip: data:video/webm;base64,YXVkaW8=",
    base64.b64encode(_WEBM),
    b"data:application/octet-stream;base64," + base64.b64encode(_WEBM),
])
def test_retention_checks_text_extensions_outside_json(owner, tmp_path, payload):
    from auditum.jcs import canonicalize_bytes

    bundle, manifest, _ = auditum.init_bundle(
        tmp_path / "plain", subject="external", profiles=["org.example.capture/1"],
    )
    path = "extensions/org.example.capture/1/clip.txt"
    (bundle / path).parent.mkdir(parents=True)
    (bundle / path).write_bytes(payload)
    manifest["entries"][path] = {
        "role": "extension", "media_type": "text/plain",
        "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
    }
    (bundle / "manifest.json").write_bytes(canonicalize_bytes(manifest))
    archive = auditum.pack(bundle, tmp_path / "plain.auditum")
    assert auditum.verify(archive).ok
    assert owner.put("/covenant", json=dict(
        name="retain", text="- do not retain: raw audio", activate=True,
    )).is_success
    response = owner.post(
        "/akousmata/auditum/import", content=archive.read_bytes(),
        headers={"Content-Type": "application/vnd.auditum+zip"},
    )
    assert response.status_code == 423 and "raw-audio" in response.text
    with akousma.AkousmataStore() as store:
        assert not store.list_auditums()


@pytest.mark.parametrize("mode", ["archive", "exchange"])
def test_no_retention_of_absent_audio_or_stripped_location(owner, tmp_path, mode):
    assert owner.put("/covenant", json=dict(
        name="retention", text="- do not retain: raw audio, location", activate=True,
    )).is_success
    with akousma.AkousmataStore(tmp_path / "sender") as source:
        record = _owned_audio(source)
        record["location"] = {"lat": 4.5, "lon": -75.1, "source": "gps"}
        rid = source.put(record)
        raw = source.export_record_as_auditum(rid, target_projection="redacted", include_audio=False)
        response = _receive_candidate(owner, source, rid, raw, mode)
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("encoding", ["binary", "json"])
def test_mounted_navigator_honors_owner_retention(owner, tmp_path, encoding):
    # Use a real loopback peer so the navigator's own request boundary also runs.
    client = TestClient(owner.app, base_url="http://127.0.0.1", client=("127.0.0.1", 53001))
    url = "/library/api/auditum/import"

    def upload(blob):
        if encoding == "json":
            return client.post(url, json={"archive_base64": base64.b64encode(blob).decode()})
        return client.post(url, content=blob, headers={"Content-Type": "application/vnd.auditum+zip"})

    assert client.put("/covenant", json=dict(
        name="retain", text="- do not retain: raw audio, location", activate=True,
    )).is_success
    for kind, fields in (
        ("raw-audio", {"media_files": [("m0", _make_wav_bytes(), "wav", "audio/wav")]}),
        ("location", {"disclosures": [{
            "schema": "auditum.disclosure/1", "audience": "private",
            "category": "location", "payload": {"label": "site"},
        }]}),
    ):
        bundle = tmp_path / kind
        auditum.init_bundle(bundle, subject="external", **fields)
        archive = auditum.pack(bundle, tmp_path / f"{kind}.auditum")
        denied = upload(archive.read_bytes())
        assert denied.status_code == 423 and kind in denied.text
    with akousma.AkousmataStore() as store:
        assert not store.list_auditums()
    auditum.init_bundle(tmp_path / "clean", subject="external")
    raw = auditum.pack(tmp_path / "clean", tmp_path / "clean.auditum").read_bytes()
    assert upload(raw).status_code == 200
    assert client.post("/background/config", json={"updates": {"incognito": True}}).is_success
    assert upload(raw).status_code == 423


def test_draft2_embeddings_observation_metadata_and_similar_auditum(owner, tmp_path):
    space_a = {
        "model": "clap-laion-htsat",
        "revision": "a" * 40,
        "preprocessing_sha256": "d" * 64,
        "dimensions": 4,
        "pooling": "mean",
        "metric": "cosine",
    }
    space_b = {**space_a, "model": "other-encoder", "revision": "b" * 40}

    with akousma.AkousmataStore() as store:
        rec_a = akousma.new_akousma(
            audio={"asset_id": "emb_obs_1", "content_hash": "sha256:" + "b" * 64, "duration_seconds": 4.2},
            originating_app="oida",
            origin="live-input",
            source_type="recorded",
            summary="wet pavement with distant bell",
            location={"lat": 6.2442, "lon": -75.5812, "label": "private-plaza", "source": "gps"},
            listening={
                "oida.moss": {
                    "created_at": "2026-12-28T00:00:00Z",
                    "payload": {
                        "caption": "bell over wet street",
                        "listening_mode": "focused",
                        "orientation_sha256": "c" * 64,
                        "input_rendition": {
                            "representation_form": "waveform",
                            "encoding": "pcm_s16le",
                            "sample_rate_hz": 16000,
                            "channels": 1,
                            "start_ms": 0.0,
                            "end_ms": 4200.0,
                        },
                        "apparatus": {
                            "provider_id": "local",
                            "model_id": "moss-v1",
                            "runtime_backend": "mps",
                        },
                        "context_policy": "independent",
                        "telemetry": {
                            "status": "complete",
                            "latency_ms": 42.5,
                            "input_tokens": 120,
                            "output_tokens": 35,
                        },
                        "human_akousma_id": "private-human-id",
                        "_private_answers": {"secret": "never-leak-this"},
                    },
                }
            },
            extensions={"akousmata.app": {"embedding": {"space": space_a, "vector": [0.5, 0.5, 0.5, 0.5]}}},
        )
        rec_a["provenance"]["consent_status"] = "owned"
        rid_a = store.put(rec_a)

        rec_near = akousma.new_akousma(
            audio={"asset_id": "emb_obs_2"},
            originating_app="oida",
            summary="rain bell nearby",
            extensions={"akousmata.app": {"embedding": {"space": space_a, "vector": [0.49, 0.51, 0.5, 0.5]}}},
        )
        rec_near["provenance"]["consent_status"] = "owned"
        rid_near = store.put(rec_near)

        rec_other_space = akousma.new_akousma(
            audio={"asset_id": "emb_obs_3"},
            originating_app="oida",
            summary="same vector different space",
            extensions={"akousmata.app": {"embedding": {"space": space_b, "vector": [0.5, 0.5, 0.5, 0.5]}}},
        )
        rec_other_space["provenance"]["consent_status"] = "owned"
        store.put(rec_other_space)

        local_archive = tmp_path / "local.auditum"
        store.export_record_as_auditum(rid_a, output_path=local_archive)

    # Local snapshot carries standardized float32 embeddings and v1.0-draft2 observation metadata.
    assert auditum.verify(local_archive).ok
    extracted = auditum.extract_embeddings(local_archive)
    assert len(extracted) == 1
    assert extracted[0].space == space_a
    assert extracted[0].path.startswith("features/sha256/") and extracted[0].path.endswith(".f32")
    assert extracted[0].feature_ref["reidentification_risk"] == "medium"

    # Cross-boundary redacted export via Oída preserves observation metadata and embedding ref
    # descriptor while stripping private fields and unapproved feature blobs fail-closed.
    exported = owner.post(
        "/akousmata/auditum/export",
        json={"akousma_id": rid_a, "projection": "redacted", "include_audio": False},
    )
    assert exported.status_code == 200, exported.text
    redacted_path = tmp_path / "redacted.auditum"
    redacted_path.write_bytes(base64.b64decode(exported.json()["archive_base64"]))
    assert auditum.verify(redacted_path).ok

    container = auditum.load_container(redacted_path)
    assert container.manifest["projection"] == "redacted"
    assert not any(p.startswith(("disclosures/", "features/")) for p in container.manifest["entries"])
    obs_layers = [
        json.loads(container.payloads[p])
        for p, entry in container.manifest["entries"].items()
        if entry["role"] == "layer" and json.loads(container.payloads[p]).get("kind") == "observation"
    ]
    assert len(obs_layers) == 2
    moss_layers = [layer for layer in obs_layers if layer.get("listening_mode") == "focused"]
    assert len(moss_layers) == 1
    obs = moss_layers[0]
    assert obs["orientation_sha256"] == "c" * 64
    assert obs["input_rendition"]["representation_form"] == "waveform"
    assert obs["input_rendition"]["sample_rate_hz"] == 16000
    assert obs["apparatus"]["model_id"] == "moss-v1"
    assert obs["context_policy"] == "independent"
    assert obs["telemetry"]["status"] == "complete"
    emb_refs = [
        ref
        for layer in obs_layers
        for ref in layer.get("feature_refs", [])
        if ref.get("kind") == "embedding"
    ]
    assert len(emb_refs) == 1
    assert emb_refs[0]["dtype"] == "float32"
    assert emb_refs[0]["embedding_space"] == space_a

    all_bytes = container.manifest_raw + b"".join(container.payloads.values())
    for secret in (b"private-plaza", b"never-leak-this", b"private-human-id", b"6.2442"):
        assert secret not in all_bytes

    # Importing the local snapshot enables model-free same-space kinship via /akousmata/auditum/{id}/similar.
    imported = owner.post(
        "/akousmata/auditum/import",
        content=local_archive.read_bytes(),
        headers={"Content-Type": "application/vnd.auditum+zip"},
    )
    assert imported.status_code == 200, imported.text
    gid = imported.json()["genesis_id"]

    sim = owner.get(f"/akousmata/auditum/{gid}/similar")
    assert sim.status_code == 200, sim.text
    matches = sim.json()["similar"]
    assert [m["akousma_id"] for m in matches] == [rid_near]
    assert matches[0]["score"] > 0.99

    assert owner.get("/akousmata/auditum/not-a-genesis/similar").status_code == 400
    assert owner.get(f"/akousmata/auditum/sha256:{'0' * 64}/similar").status_code == 404


def test_equal_quiet_hours_refuse_every_minute_like_auditum():
    from oida.covenant import CovenantEngine, parse_covenant

    covenant = parse_covenant("- quiet hours: 06:00-06:00 UTC\n")
    engine = CovenantEngine(covenant)
    enforcer = auditum.PolicyEnforcer([covenant.to_auditum_policy()])
    for minute in range(24 * 60):
        now = time.gmtime(minute * 60)
        timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", now)
        assert enforcer.check_input_window(occurred_at=timestamp)["allowed"] is False, timestamp
        assert engine.refuse_quiet_hours(now=now) is not None, timestamp


@pytest.mark.parametrize(("grammar", "key"), [("auditum-policy-v1", "policy_id"), ("listening-controls-v1", "profile_id")])
def test_bom_fenced_policy_preserves_id_and_source_bytes(tmp_path, grammar, key):
    from oida.covenant import CovenantStore

    text = (
        f"\ufeff```{grammar}\r\n{key}: rain/1\r\n"
        "feature_policy:\r\n  forbid_reconstructable_features: true\r\n"
        "```\r\nListen to the rain.\r\n"
    )
    expected = auditum.compile_listening_markdown(text.encode("utf-8"))
    store = CovenantStore(tmp_path)
    saved = store.save("outer", text)
    assert saved.to_auditum_policy() == expected
    store.activate("outer")
    loaded = store.active()
    assert loaded.sha256 == expected["source_document_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert loaded.to_auditum_policy() == expected
    assert expected["policy_id"] == "rain/1"


def test_covenant_to_auditum_policy_and_unverified_policy_ref_fails_closed(owner):
    from oida.covenant import parse_covenant

    text = (
        "# creek covenant\n"
        "covenant: creek-policy/2\n\n"
        "## rules\n"
        "- ignore: speech\n"
        "- do not reveal: transcript, speaker identity, affect, song identity, events, spectral detail\n"
        "- do not retain: raw audio, location, memory\n"
        "- coarsen: location to 2.5 km\n"
        "- max window: 15 s\n"
        "- quiet hours: 22:00-06:00\n"
        "- require speech-free audio\n\n"
        "## commitments\n"
        "- stay quiet by the bank\n"
    )
    cov = parse_covenant(text)
    compiled = cov.to_auditum_policy()
    policy = compiled["policy"]
    auditum.validate_policy(policy)
    assert compiled["policy_id"] == "creek-policy/2"
    assert compiled["source_document_sha256"] == cov.sha256
    assert compiled["policy_profile_sha256"] == auditum.policy_profile_sha256(policy)

    c = policy["constraints"]
    assert set(c["forbidden_extractions"]) >= {
        "speech_transcript", "speaker_identity", "speaker_biometrics",
        "affect", "song_identity", "exact_location", "raw_events",
        "spectral_detail", "inline_audio",
    }
    assert c["media_policy"]["allowed_statuses"] == ["withheld", "absent"]
    assert c["media_policy"]["forbid_audio_previews"] is True
    assert c["media_policy"]["require_speech_free"] is True
    assert c["media_policy"]["max_window_ms"] == 15000.0
    # Floating local quiet hours must NOT be emitted as quiet_hours_utc!
    assert "quiet_hours_utc" not in c["media_policy"]
    assert policy["ext"]["oida.covenant/1"]["local_quiet_hours"] == [
        {"start": "22:00", "end": "06:00", "timezone": "local"}
    ]
    assert c["feature_policy"]["forbid_reconstructable_features"] is True
    assert c["feature_policy"]["allow_low_res_spectral"] is False
    assert c["redaction_policy"]["location_coarsening_km"] == 2.5
    assert set(c["redaction_policy"]["isolate_categories"]) >= {
        "transcript", "identity", "biometric", "location",
    }
    assert c["opacity_and_silence"]["forbid_policy_prose_in_public_layers"] is True
    assert c["opacity_and_silence"]["forbid_silent_omission"] is True
    assert c["opacity_and_silence"]["coded_silence_default_outcome"] == "refuse"
    assert "stay quiet by the bank" not in json.dumps(policy)

    fenced = (
        "# fenced policy\n\n"
        "```auditum-policy-v1\n"
        "policy_id: fenced-policy/1\n"
        "feature_policy:\n"
        "  forbid_reconstructable_features: true\n"
        "  allow_low_res_spectral: false\n"
        "```\n"
    )
    fenced_compiled = parse_covenant(fenced).to_auditum_policy()
    expected = auditum.compile_listening_markdown(fenced)
    assert fenced_compiled == expected

    # An explicit fenced policy_id starting with "policy:" must NOT be overwritten.
    explicit_prefix = (
        "# outer covenant\n"
        "covenant: outer-id/1\n\n"
        "```auditum-policy-v1\n"
        "policy_id: policy:explicit-name\n"
        "feature_policy:\n"
        "  forbid_reconstructable_features: true\n"
        "```\n"
    )
    prefix_compiled = parse_covenant(explicit_prefix).to_auditum_policy()
    prefix_expected = auditum.compile_listening_markdown(explicit_prefix)
    assert prefix_compiled == prefix_expected
    assert prefix_compiled["policy_id"] == "policy:explicit-name"

    # Explicit fixed-offset quiet hours (e.g. Bogota -05:00) convert accurately to UTC
    # and match runtime refuse_quiet_hours() decisions.
    bogota_cov = parse_covenant("# bogota\n## rules\n- quiet hours: 22:00-06:00 -05:00\n")
    bogota_pol = bogota_cov.to_auditum_policy()["policy"]
    assert bogota_pol["constraints"]["media_policy"]["quiet_hours_utc"] == [
        {"start_hour": 3, "start_minute": 0, "end_hour": 11, "end_minute": 0}
    ]
    from oida.covenant import CovenantEngine
    enforcer = auditum.PolicyEnforcer([bogota_pol])
    bogota_engine = CovenantEngine(bogota_cov)
    # 08:00Z == 03:00 in Bogota (-05:00) -> inside quiet hours!
    t_03_bog = time.struct_time((2026, 12, 29, 8, 0, 0, 1, 363, 0))
    assert not enforcer.check_input_window(occurred_at="2026-12-29T08:00:00Z")["allowed"]
    with patch("time.mktime", lambda s: 1798531200):  # 2026-12-29T08:00:00Z
        assert bogota_engine.refuse_quiet_hours(now=t_03_bog) is not None
    # 23:00Z == 18:00 in Bogota (-05:00) -> outside quiet hours!
    t_18_bog = time.struct_time((2026, 12, 28, 23, 0, 0, 0, 362, 0))
    assert enforcer.check_input_window(occurred_at="2026-12-28T23:00:00Z")["allowed"]
    with patch("time.mktime", lambda s: 1798498800):  # 2026-12-28T23:00:00Z
        assert bogota_engine.refuse_quiet_hours(now=t_18_bog) is None

    # Bogota local TZ floating quiet hours are never converted as UTC.
    bogota_floating = parse_covenant("# bogota floating\n## rules\n- quiet hours: 22:00-06:00\n")
    floating_pol = bogota_floating.to_auditum_policy()["policy"]
    assert "quiet_hours_utc" not in floating_pol["constraints"].get("media_policy", {})
    assert auditum.PolicyEnforcer([floating_pol]).check_input_window(occurred_at="2026-12-28T23:00:00Z")["allowed"]

    # Floating equal endpoints (06:00-06:00, 00:00-00:00) denote full-day quiet in every TZ -> match Auditum across all 1,440 minutes.
    for span in ("06:00-06:00", "00:00-00:00"):
        eq_cov = parse_covenant(f"# floating equal {span}\n## rules\n- quiet hours: {span}\n")
        eq_pol = eq_cov.to_auditum_policy()["policy"]
        eq_engine = CovenantEngine(eq_cov)
        eq_enforcer = auditum.PolicyEnforcer([eq_pol])
        assert eq_pol["constraints"]["media_policy"]["quiet_hours_utc"] == [
            {"start_hour": 0, "start_minute": 0, "end_hour": 0, "end_minute": 0}
        ]
        for minute_of_day in range(1440):
            hh, mm = divmod(minute_of_day, 60)
            st = time.struct_time((2026, 12, 28, hh, mm, 0, 0, 362, 0))
            assert eq_engine.refuse_quiet_hours(now=st) is not None
            assert eq_enforcer.check_input_window(occurred_at=f"2026-12-28T{hh:02d}:{mm:02d}:00Z")["allowed"] is False

    # Unmatched historical policy_ref MUST fail closed on non-local export and offer.
    with akousma.AkousmataStore() as store:
        unmatched_id = _covenant_dsp_record(store, register_covenant=False)["akousma_id"]
    denied_export = owner.post(
        "/akousmata/auditum/export",
        json={"akousma_id": unmatched_id, "projection": "redacted", "include_audio": False},
    )
    assert denied_export.status_code == 400
    assert "Unverified policy_ref" in denied_export.text
    denied_offer = owner.post(
        "/owner/exchange/auditum-offer",
        json=dict(
            record_id=unmatched_id, recipient_id="peer", permission_ref="owner",
            idempotency_key="unverified-policy", projection="redacted", include_audio=False,
        ),
    )
    assert denied_offer.status_code == 400
    assert "Unverified policy_ref" in denied_offer.text


def _build_feature_archive(
    tmp_path: Path, state: str, *, sfl_akousma_id: str | None = None
) -> tuple[bytes, str]:
    from auditum.tensors import encode_tensor

    name = f"feat-{state}-{sfl_akousma_id or 'ext'}"
    bundle_dir = tmp_path / name
    source_sha = "0" * 64
    if sfl_akousma_id:
        with akousma.AkousmataStore(tmp_path / f"seed-{name}") as seed_store:
            rec = akousma.new_akousma(audio={"asset_id": "recon_seed"}, originating_app="oida")
            rec["akousma_id"] = sfl_akousma_id
            rec["provenance"]["consent_status"] = "owned"
            seed_store.put(rec)
            source_sha = seed_store.record_sha256(sfl_akousma_id)
            base_archive = tmp_path / f"base-{name}.auditum"
            seed_store.export_record_as_auditum(
                sfl_akousma_id, output_path=base_archive, target_projection="full", local_only=True,
            )
        bundle = auditum.unpack(base_archive, bundle_dir)
    else:
        bundle, _, _ = auditum.init_bundle(bundle_dir, subject=state, projection="full")

    if state == "reconstructable_spectral":
        blob = encode_tensor([[1.0 + 0.5j, 0.2 - 0.1j]], [1, 2], "complex64")
        fsha = hashlib.sha256(blob).hexdigest()
        ext = "bin"
        fref = {
            "sha256": fsha,
            "mime": "application/octet-stream",
            "kind": "stft_complex",
            "path": f"features/sha256/{fsha}.{ext}",
            "dtype": "complex64",
            "representation_class": "spectral_tensor",
            "reconstructability": "reconstructable_spectral",
            "tensor": {"shape": [1, 2], "layout": "c_contiguous_le", "axes": ["frame", "freq_bin"]},
            "spectral": {"transform": "stft", "phase_preserved": True, "sample_rate_hz": 16000},
        }
    elif state == "invertible_codec_tokens":
        blob = encode_tensor([1, 2, 3, 4], [4], "int32")
        fsha = hashlib.sha256(blob).hexdigest()
        ext = "bin"
        fref = {
            "sha256": fsha,
            "mime": "application/octet-stream",
            "kind": "codec_tokens",
            "path": f"features/sha256/{fsha}.{ext}",
            "dtype": "int32",
            "representation_class": "codec_tokens",
            "reconstructability": "invertible_codec_tokens",
            "tensor": {"shape": [4], "layout": "c_contiguous_le", "axes": ["frame"]},
            "codec_space": {
                "codec_id": "encodec-24khz",
                "frame_rate_hz": 75.0,
                "n_codebooks": 1,
                "decoder_available_publicly": True,
            },
        }
    elif state == "low_res_spectral":
        blob = encode_tensor([[0.1, 0.2, 0.3, 0.4]], [1, 4], "float32")
        fsha = hashlib.sha256(blob).hexdigest()
        ext = "f32"
        fref = {
            "sha256": fsha,
            "mime": "application/octet-stream",
            "kind": "mel_coarse",
            "path": f"features/sha256/{fsha}.{ext}",
            "dtype": "float32",
            "representation_class": "spectral_tensor",
            "reconstructability": "low_res_spectral",
            "tensor": {"shape": [1, 4], "layout": "c_contiguous_le", "axes": ["frame", "mel_bin"]},
            "spectral": {"transform": "mel", "phase_preserved": False, "n_bins": 4, "sample_rate_hz": 16000},
        }
    elif state == "non_invertible_summary":
        blob = auditum.encode_embedding_f32([0.5, 0.5, 0.5, 0.5])
        fsha = hashlib.sha256(blob).hexdigest()
        ext = "f32"
        fref = {
            "sha256": fsha,
            "mime": auditum.EMBEDDING_MIME,
            "kind": "embedding",
            "path": f"features/sha256/{fsha}.{ext}",
            "dtype": "float32",
            "reconstructability": "non_invertible_summary",
            "embedding_space": {
                "model": "test-enc", "revision": "a" * 40,
                "preprocessing_sha256": "b" * 64, "dimensions": 4,
                "pooling": "mean", "metric": "cosine",
            },
        }
    else:
        blob = b"\x01\x02\x03\x04\x05\x06\x07\x08"
        fsha = hashlib.sha256(blob).hexdigest()
        ext = "bin"
        fref = {
            "sha256": fsha,
            "mime": "application/octet-stream",
            "kind": "opaque_blob",
            "path": f"features/sha256/{fsha}.{ext}",
            "reconstructability": "unknown",
        }

    auditum.append_layer(
        bundle,
        {
            "kind": "observation",
            "listener": {"type": "model", "id": "test-listener"},
            "time_basis": "unanchored",
            "tiers": [],
            "feature_refs": [fref],
        },
        features=[(blob, ext, fref["mime"])],
    )
    archive = auditum.pack(bundle, tmp_path / f"{name}.auditum")
    assert auditum.verify(archive).ok
    return archive.read_bytes(), source_sha


@pytest.mark.parametrize("state", ["reconstructable_spectral", "invertible_codec_tokens", "unknown"])
@pytest.mark.parametrize("mode", ["archive", "canonical", "navigator", "exchange", "offer"])
def test_reconstructability_gate_blocks_raw_audio_forbidden_features(owner, tmp_path, monkeypatch, state, mode):
    from oida import listening_bundles

    assert owner.put("/covenant", json=dict(
        name="no-raw", text="- do not retain: raw audio", activate=True,
    )).is_success
    rid = "akm_recon_guard"
    raw, source_sha = _build_feature_archive(
        tmp_path, state, sfl_akousma_id=rid if mode == "exchange" else None
    )

    if mode == "archive":
        res = owner.post("/akousmata/auditum/import", content=raw, headers={"Content-Type": "application/vnd.auditum+zip"})
    elif mode == "canonical":
        res = owner.post(
            "/akousmata/auditum/import",
            json={"archive_base64": base64.b64encode(raw).decode(), "import_akousma": True},
        )
    elif mode == "navigator":
        nav_client = TestClient(owner.app, base_url="http://127.0.0.1", client=("127.0.0.1", 53001))
        res = nav_client.post("/library/api/auditum/import", content=raw, headers={"Content-Type": "application/vnd.auditum+zip"})
    elif mode == "exchange":
        summary = auditum_bridge.auditum_summary_for_index(raw)
        res = owner.post("/owner/exchange/auditum-receive", json=dict(
            contract=AUDITUM_EXCHANGE_CONTRACT, sender_id="peer", idempotency_key=f"recon-{state}",
            recipient_id=owner.get("/owner/exchange/capabilities").json()["recipient_id"],
            permission_ref="transfer", projection=summary["projection"], genesis_id=summary["genesis_id"],
            source_akousma_id=rid, source_sha256=source_sha,
            archive_sha256=summary["archive_sha256"],
            archive_base64=base64.b64encode(raw).decode(),
        ))
    else:
        with akousma.AkousmataStore() as store:
            rec = _owned_audio(store)
            offer_rid = store.put(rec)
        orig_export = listening_bundles.export_projection
        monkeypatch.setattr(
            listening_bundles,
            "export_projection",
            lambda *a, **kw: {**orig_export(*a, **kw), "archive_bytes": raw, "sha256": hashlib.sha256(raw).hexdigest()},
        )
        res = owner.post("/owner/exchange/auditum-offer", json=dict(
            record_id=offer_rid, recipient_id="peer", permission_ref="owner",
            idempotency_key=f"offer-recon-{state}", projection="redacted", include_audio=False,
        ))

    assert res.status_code == 423, (mode, state, res.text)
    assert state in res.text
    with akousma.AkousmataStore() as store:
        assert not store.list_auditums()
        assert store.get(rid) is None


def test_reconstructability_gate_respects_low_res_spectral_and_non_invertible(owner, tmp_path):
    low_res, _ = _build_feature_archive(tmp_path, "low_res_spectral")
    summary_only, _ = _build_feature_archive(tmp_path, "non_invertible_summary")

    assert owner.put("/covenant", json=dict(
        name="no-raw", text="- do not retain: raw audio", activate=True,
    )).is_success
    headers = {"Content-Type": "application/vnd.auditum+zip"}
    assert owner.post("/akousmata/auditum/import", content=summary_only, headers=headers).status_code == 200
    assert owner.post("/akousmata/auditum/import", content=low_res, headers=headers).status_code == 200

    for rule_text in ("- do not retain: low-res spectral", "- do not reveal: spectral detail"):
        assert owner.put("/covenant", json=dict(name="no-low", text=rule_text, activate=True)).is_success
        denied = owner.post("/akousmata/auditum/import", content=low_res, headers=headers)
        assert denied.status_code == 423, (rule_text, denied.text)
        assert "low_res_spectral" in denied.text


@pytest.mark.parametrize("state", ["low_res_spectral", "non_invertible_summary"])
def test_reconstructability_gate_accepts_pathless_feature_refs(owner, tmp_path, state):
    from auditum.tensors import encode_tensor

    bundle, _, _ = auditum.init_bundle(tmp_path / f"pathless-{state}", subject=state, projection="full")
    if state == "low_res_spectral":
        blob = encode_tensor([[0.1, 0.2, 0.3, 0.4]], [1, 4], "float32")
        fsha = hashlib.sha256(blob).hexdigest()
        ext = "f32"
        fref = {
            "sha256": fsha,
            "mime": "application/octet-stream",
            "kind": "mel_coarse",
            "dtype": "float32",
            "representation_class": "spectral_tensor",
            "reconstructability": "low_res_spectral",
            "tensor": {"shape": [1, 4], "layout": "c_contiguous_le", "axes": ["frame", "mel_bin"]},
            "spectral": {"transform": "mel", "phase_preserved": False, "n_bins": 4, "sample_rate_hz": 16000},
        }
    else:
        blob = auditum.encode_embedding_f32([0.5, 0.5, 0.5, 0.5])
        fsha = hashlib.sha256(blob).hexdigest()
        ext = "f32"
        fref = {
            "sha256": fsha,
            "mime": auditum.EMBEDDING_MIME,
            "kind": "embedding",
            "dtype": "float32",
            "reconstructability": "non_invertible_summary",
            "embedding_space": {
                "model": "test-enc", "revision": "a" * 40,
                "preprocessing_sha256": "b" * 64, "dimensions": 4,
                "pooling": "mean", "metric": "cosine",
            },
        }
    auditum.append_layer(
        bundle,
        {
            "kind": "observation",
            "listener": {"type": "model", "id": "test-listener"},
            "time_basis": "unanchored",
            "tiers": [],
            "feature_refs": [fref],
        },
        features=[(blob, ext, fref["mime"])],
    )
    archive = auditum.pack(bundle, tmp_path / f"pathless-{state}.auditum")
    assert auditum.verify(archive).ok
    assert owner.put("/covenant", json=dict(name="no-raw", text="- do not retain: raw audio", activate=True)).is_success
    res = owner.post(
        "/akousmata/auditum/import",
        content=archive.read_bytes(),
        headers={"Content-Type": "application/vnd.auditum+zip"},
    )
    assert res.status_code == 200, res.text


def test_mounted_auditum_media_route_audience_forwarding_and_range(owner, tmp_path):
    wav = _make_wav_bytes(1600)
    with akousma.AkousmataStore(tmp_path / "source") as source:
        uri = source.put_audio(wav, ext="wav")
        rec = akousma.new_akousma(
            audio={"asset_id": "media_clip", "uri": uri, "content_hash": "sha256:" + hashlib.sha256(wav).hexdigest()},
            originating_app="oida",
            summary="media playback check",
        )
        rec["created_at"] = "2020-01-01T00:00:00Z"
        rec["provenance"]["consent_status"] = "owned"
        rid = source.put(rec)
        raw = source.export_record_as_auditum(
            rid, target_projection="redacted", local_only=False, media_release_audience="research",
        )

    headers = {"Content-Type": "application/vnd.auditum+zip"}
    imp = owner.post("/akousmata/auditum/import?audience=research", content=raw, headers=headers)
    assert imp.status_code == 200, imp.text
    gid = imp.json()["genesis_id"]
    archive_sha = imp.json()["archive_sha256"]

    # Imported archives cannot self-authorize playback before local host approval.
    pre_detail = owner.get(f"/akousmata/auditum/{gid}", params={"audience": "research"}).json()
    pre_media = pre_detail["media"][0]
    assert pre_media["playable"] is False
    assert owner.get(f"/akousmata/auditum/{gid}/media/{pre_media['id']}", params={"audience": "research"}).status_code == 403

    # Record the host approval for the verified media_release receipt(s).
    with akousma.AkousmataStore() as store:
        _, _, container, layers, _ = store.verified_auditum(gid)
        receipts = [
            lid for lid, layer in layers.items()
            if layer.get("subtype") == "media_release"
            and any(r.get("audience") == "research" and not r.get("revoked") for r in layer.get("media_releases", []))
        ]
        assert receipts
        store.approve_auditum_media(archive_sha, audience="research", receipt_ids=receipts)

    # Direct Oída inspect forwards audience and emits Oída-relative media_url.
    detail = owner.get(f"/akousmata/auditum/{gid}", params={"audience": "research"}).json()
    media_item = detail["media"][0]
    assert media_item["playable"] is True
    assert media_item["media_url"] == f"/akousmata/auditum/{gid}/media/{media_item['id']}?audience=research"

    # Full 200 playback, partial 206 range, invalid 416 range, and unauthorized 403 audience.
    full = owner.get(media_item["media_url"])
    assert full.status_code == 200
    assert full.content == wav
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers["cache-control"] == "no-store"

    part = owner.get(media_item["media_url"], headers={"Range": "bytes=0-15"})
    assert part.status_code == 206
    assert part.content == wav[:16]
    assert part.headers["content-range"] == f"bytes 0-15/{len(wav)}"

    bad_range = owner.get(media_item["media_url"], headers={"Range": f"bytes={len(wav) + 10}-{len(wav) + 20}"})
    assert bad_range.status_code == 416

    wrong_aud = owner.get(f"/akousmata/auditum/{gid}/media/{media_item['id']}", params={"audience": "other"})
    assert wrong_aud.status_code == 403

    # Mounted navigator /library route enforces host authorization and forwards audience.
    nav_remote = TestClient(owner.app, base_url="http://127.0.0.1")
    assert nav_remote.get(f"/library/api/auditum/{gid}/media/{media_item['id']}", params={"audience": "research"}).status_code == 403
    nav_local = TestClient(owner.app, base_url="http://127.0.0.1", client=("127.0.0.1", 53001))
    nav_detail = nav_local.get(f"/library/api/auditum/{gid}", params={"audience": "research"}).json()
    assert nav_detail["media"][0]["media_url"] == f"/library/api/auditum/{gid}/media/{media_item['id']}?audience=research"
    assert nav_local.get(nav_detail["media"][0]["media_url"]).content == wav
    assert nav_local.get(f"/library/api/auditum/{gid}/media/{media_item['id']}", params={"audience": "other"}).status_code == 403
    assert owner.get(media_item["media_url"], headers={"Host": "evil.example"}).status_code == 403

    # Causal revocation blocks both Oída and mounted navigator playback.
    origin = tmp_path / "media-src.auditum"
    origin.write_bytes(raw)
    bundle = auditum.unpack(origin, tmp_path / "media-revoked")
    auditum.append_layer(bundle, {
        "kind": "governance", "subtype": "media_release", "authority": "steward",
        "media_releases": [{
            "genesis_id": gid, "media_sha256": media_item["sha256"],
            "audience": "research", "authorized_by": "steward", "basis": "withdrawn", "revoked": True,
        }],
    }, created_at="2020-01-02T00:00:00Z")
    revoked_bytes = auditum.pack(bundle, tmp_path / "media-revoked.auditum").read_bytes()
    assert owner.post("/akousmata/auditum/import", content=revoked_bytes, headers=headers).status_code == 200
    assert owner.get(media_item["media_url"]).status_code == 403
    assert nav_local.get(nav_detail["media"][0]["media_url"]).status_code == 403

    # Forgetting returns 404 on both routes.
    with akousma.AkousmataStore() as store:
        assert store.forget_auditum(gid)
    assert owner.get(media_item["media_url"]).status_code == 404
    assert nav_local.get(nav_detail["media"][0]["media_url"]).status_code == 404


def test_capabilities_advertise_auditum_draft3(owner):
    exch = owner.get("/owner/exchange/capabilities").json()["auditum"]
    assert exch["spec_version"] == "v1.0-draft3"
    assert exch["package_version"] == "0.3.0"
    assert exch["media_type"] == "application/vnd.auditum+zip"
    assert exch["default_projection"] == "redacted"
    assert exch["policy_schema"] == "auditum.policy/1"
    assert exch["reconstructability_gate"] is True
    assert exch["projections"] == ["full", "redacted", "absent"]
    assert "thin" not in exch["projections"]
    schemas = owner.app.openapi()["components"]["schemas"]
    for model in ("AuditumOfferRequest", "AuditumExchangePacket"):
        assert schemas[model]["properties"]["projection"]["enum"] == exch["projections"]
    for route in ("offer", "receive"):
        response = owner.post(f"/owner/exchange/auditum-{route}", json={"projection": "thin"})
        assert response.status_code == 422
        errors = [e for e in response.json()["detail"] if e["loc"][-1] == "projection"]
        assert len(errors) == 1 and "thin" not in errors[0]["msg"]
    assert exch["endpoints"]["media"] == "/akousmata/auditum/{genesis_id}/media/{media_id}"

    gw = owner.get("/gateway").json()
    assert gw["components"]["auditum"]["spec_version"] == "v1.0-draft3"
    assert gw["components"]["auditum"]["package_version"] == "0.3.0"
    assert gw["components"]["auditum"]["media_type"] == "application/vnd.auditum+zip"
    assert gw["auditum"]["projections"] == ["full", "redacted", "absent"]
    assert "thin" not in gw["auditum"]["projections"]
    assert gw["auditum"]["reconstructability_gate"] is True


@pytest.mark.parametrize("server", ["http://localhost", "https://owner.example"])
def test_owner_http_requests_are_direct_and_do_not_redirect(monkeypatch, server):
    from harness import http_client

    monkeypatch.setattr(http_client, "_owners", {})
    monkeypatch.setattr(http_client, "workspace_id", lambda: None)
    monkeypatch.setattr(http_client, "workspace_generation", lambda: None)
    monkeypatch.setattr(http_client, "_compat_env", lambda *args: None)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: pytest.fail("inherited environment proxies"))
    calls = []

    def fake_open(opener, request, *, timeout):
        assert any(isinstance(h, http_client._NoRedirectHandler) for h in opener.handlers)
        calls.append(request.selector)
        if request.selector == "/owner/identity":
            data = json.dumps(dict(contract="centaur/owner-identity/v1", mode="legacy",
                                   owner="oida", binding="a" * 64)).encode()
        else:
            data = b"archive" if request.selector == "/binary" else b"{}"
        response = io.BytesIO(data)
        response.status = 200
        response.headers = {}
        return response

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake_open)
    assert http_client.post_bytes(server, "/binary", {}) == (b"archive", {})
    assert http_client.post_json(server, "/json", {}) == {}
    assert http_client.get_json(server, "/health") == {}
    assert calls == ["/owner/identity", "/binary", "/owner/identity", "/json", "/health"]


def test_memory_cli_auditum_commands(owner, tmp_path, monkeypatch, capsys):
    from argparse import Namespace
    from harness import akoe_cli

    with akousma.AkousmataStore() as store:
        rid = store.put(_owned_audio(store))

    def fake_post(server, endpoint, payload, timeout=600):
        resp = owner.post(endpoint, json=payload)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def fake_post_bytes(server, endpoint, payload, *, accept="application/vnd.auditum+zip", timeout=600, max_response_bytes=64 * 1024 * 1024):
        resp = owner.post(endpoint, json=payload, headers={"Accept": accept})
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("application/vnd.auditum+zip")
        assert len(resp.content) <= max_response_bytes
        return resp.content, {k.lower(): v for k, v in resp.headers.items()}

    def fake_get(server, endpoint, timeout=120):
        resp = owner.get(endpoint)
        assert resp.status_code == 200, resp.text
        return resp.json()

    monkeypatch.setattr(akoe_cli, "post_json", fake_post)
    monkeypatch.setattr(akoe_cli, "post_bytes", fake_post_bytes)
    monkeypatch.setattr(akoe_cli, "get_json", fake_get)

    out_file = tmp_path / "cli-export.auditum"
    akoe_cli.run_memory(Namespace(
        action="export-auditum", query=rid, akousma_id=None, genesis_id=None, path=None,
        output=str(out_file), projection="redacted", include_audio=False,
        audience=None, authority=None, basis=None, verify_signatures=False,
        import_akousma=False, limit=None, trace_id=None, server="http://127.0.0.1",
    ))
    exported = json.loads(capsys.readouterr().out)
    assert exported["projection"] == "redacted"
    assert out_file.is_file() and auditum.verify(out_file).ok
    assert "archive_base64" not in exported

    akoe_cli.run_memory(Namespace(
        action="import-auditum", query=str(out_file), akousma_id=None, genesis_id=None, path=None,
        output=None, projection="redacted", include_audio=False,
        audience=None, authority=None, basis=None, verify_signatures=False,
        import_akousma=False, limit=None, trace_id=None, server="http://127.0.0.1",
    ))
    imported = json.loads(capsys.readouterr().out)
    gid = imported["genesis_id"]
    assert imported["imported"] is True

    akoe_cli.run_memory(Namespace(
        action="inspect-auditum", query=gid, akousma_id=None, genesis_id=None, path=None,
        output=None, projection="redacted", include_audio=False,
        audience="research", authority=None, basis=None, verify_signatures=False,
        import_akousma=False, limit=None, trace_id=None, server="http://127.0.0.1",
    ))
    inspected = json.loads(capsys.readouterr().out)
    assert inspected["genesis_id"] == gid

    akoe_cli.run_memory(Namespace(
        action="inspect-auditum", query=None, akousma_id=None, genesis_id=None, path=None,
        output=None, projection="redacted", include_audio=False,
        audience=None, authority=None, basis=None, verify_signatures=False,
        import_akousma=False, limit=5, trace_id=None, server="http://127.0.0.1",
    ))
    listed = json.loads(capsys.readouterr().out)
    assert listed["total"] == 1


def test_memory_cli_export_auditum_streams_over_12mb_binary(owner, tmp_path, monkeypatch, capsys):
    from argparse import Namespace
    from harness import akoe_cli

    big_wav = b"RIFF" + (12 * 1024 * 1024 + 4096).to_bytes(4, "little") + b"WAVE" + (b"\x00" * (12 * 1024 * 1024 + 4092))
    with akousma.AkousmataStore() as store:
        uri = store.put_audio(big_wav, ext="wav")
        rec = akousma.new_akousma(
            audio={"asset_id": "big_clip", "uri": uri, "content_hash": "sha256:" + hashlib.sha256(big_wav).hexdigest()},
            originating_app="oida",
            summary="large binary export",
        )
        rec["provenance"]["consent_status"] = "owned"
        rid = store.put(rec)

    def fake_post_bytes(server, endpoint, payload, *, accept="application/vnd.auditum+zip", timeout=600, max_response_bytes=64 * 1024 * 1024):
        assert endpoint == "/akousmata/auditum/export?format=binary"
        resp = owner.post(endpoint, json=payload, headers={"Accept": accept})
        assert resp.status_code == 200, resp.text
        assert len(resp.content) > 12 * 1024 * 1024
        assert len(resp.content) <= max_response_bytes
        return resp.content, {k.lower(): v for k, v in resp.headers.items()}

    monkeypatch.setattr(akoe_cli, "post_bytes", fake_post_bytes)
    out_file = tmp_path / "big-export.auditum"
    akoe_cli.run_memory(Namespace(
        action="export-auditum", query=rid, akousma_id=None, genesis_id=None, path=None,
        output=str(out_file), projection="redacted", include_audio=True,
        audience="research", authority=None, basis=None, verify_signatures=False,
        import_akousma=False, limit=None, trace_id=None, server="http://127.0.0.1",
    ))
    exported = json.loads(capsys.readouterr().out)
    assert exported["bytes"] > 12 * 1024 * 1024
    assert out_file.is_file() and out_file.stat().st_size == exported["bytes"]
    assert auditum.verify(out_file).ok


def test_memory_rail_auditum_ui_safe_dom():
    root = Path(__file__).resolve().parents[1]
    html = (root / "oida/static/index.html").read_text(encoding="utf-8")
    js = (root / "oida/static/app.js").read_text(encoding="utf-8")
    owner_js = (root / "oida/static/owner.js").read_text(encoding="utf-8")

    assert 'id="memoryAuditumProjection"' in html
    assert '<option value="redacted" selected>redacted</option>' in html
    assert '<option value="thin">' not in html
    assert 'id="memoryAuditumAudience"' in html
    assert 'id="memoryAuditumImport"' in html
    assert 'id="memoryAuditumFile"' in html
    assert 'id="memoryAuditumList"' in html
    assert "/static/app.js?v=34" in html
    assert "/static/owner.js?v=34" in html
    assert "/static/styles.css?v=33" in html

    assert "Array.isArray(result.records)" in js
    assert '["auditum", "Export .auditum"]' in js
    assert "application/vnd.auditum+zip" in js
    assert "loadAuthorizedAudio" in js
    assert "URL.createObjectURL(blob)" in js
    assert "URL.revokeObjectURL" in js
    assert 'new Set(["redacted", "absent", "full"])' in js
    assert "workspaceBoundRead" in owner_js
    assert '"/akousmata/auditum"' in owner_js
    assert '"/akousmata/audio/"' in owner_js

    for fn_name in ("exportAkousmaAuditum", "refreshAuditums", "importAuditumFile", "openAuditum", "loadAuthorizedAudio"):
        start = js.index(f"function {fn_name}(")
        end = js.index("\nasync function ", start + 1) if "\nasync function " in js[start + 1:] else js.index("\nfunction ", start + 1)
        body = js[start:end]
        assert "innerHTML" not in body, f"innerHTML found in {fn_name}"
        assert "outerHTML" not in body, f"outerHTML found in {fn_name}"
        assert "insertAdjacentHTML" not in body, f"insertAdjacentHTML found in {fn_name}"
