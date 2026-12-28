"""Auditum Record integration tests inside Oída: export/import, Tier 0, and disclosure-pruned exchange."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import tempfile
import wave
from pathlib import Path

import akousma
import auditum
import pytest
from fastapi.testclient import TestClient

from oida.listening_bundles import AUDITUM_PASSES_CONTRACT, export_auditum_passes, receive_auditum
from oida.record_exchange import AUDITUM_EXCHANGE_CONTRACT, REQUIRED
from oida.server import create_app

VECTORS_DIR = Path(__file__).resolve().parents[2] / "auditum-record" / "conformance" / "vectors"


def _make_wav_bytes(frames: int = 800, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(bytes((i % 251) for i in range(frames * 2)))
    return buf.getvalue()


def _covenant_dsp_record(store: akousma.AkousmataStore) -> dict:
    # Build a v1.7-compatible record carrying:
    # - a content-withholding covenant (blocks legacy whole-record exchange)
    # - sensitive GPS location & _private_answers
    # - a >40 KiB DSP similarityVector (offloaded into features/sha256/*.json)
    big_vector = [round((i % 97) / 97.0, 6) for i in range(6000)]
    rec = akousma.new_akousma(
        audio={"asset_id": "cap_cov_dsp_1"},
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

    # Verify archive structure: valid auditum/1, GPS/_private_answers stripped, DSP offloaded.
    archive_file = tmp_path / "exchange.auditum"
    archive_file.write_bytes(raw_archive)
    report = auditum.verify(archive_file, verify_signatures=False)
    assert report.ok, report.errors

    container = auditum.load_container(archive_file)
    assert container.manifest["projection"] == "redacted"
    assert any(p.startswith("features/sha256/") for p in container.manifest["entries"])
    # Ensure no sensitive disclosure strings leaked anywhere in manifest or payloads.
    combined_text = container.manifest_raw.decode("utf-8", errors="replace") + "\n".join(
        blob.decode("utf-8", errors="replace")
        for path, blob in container.payloads.items()
        if not path.startswith("features/")
    )
    for forbidden in ("6.2442", "-75.5812", "private-creek", "owner-only-secret-response"):
        assert forbidden not in combined_text

    # Confirm sender canonical record stayed untouched.
    with akousma.AkousmataStore(sender_store_dir) as s_store:
        assert s_store.record_sha256(source_id) == sha_before

    # Receive on receiver instance, verify idempotency replay and conflict guard.
    monkeypatch.setenv("OIDA_DATA_DIR", str(receiver_runtime))
    monkeypatch.setenv("AKOUSMATA_PATH", str(receiver_store_dir))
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
        json={"akousma_id": rid, "projection": "full", "include_audio": True},
    )
    assert denied.status_code == 400
    assert "Spectral-retained" in denied.text
    # Metadata-only export without audio succeeds cleanly.
    ok = client.post(
        "/akousmata/auditum/export",
        json={"akousma_id": rid, "projection": "full", "include_audio": False},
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
