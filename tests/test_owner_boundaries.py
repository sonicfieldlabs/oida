"""Policy, projection and persistence at the owner boundary."""

import hashlib
from unittest.mock import patch

import pytest

from oida.delivery_client import DeliveryClient
from oida.listening_identity import ListeningIdentityConflict, ListeningIdentityStore
from oida.listening_response import MAX_SUMMARY_BYTES, compact_listening_result, encoded
from test_source_capture import setup  # noqa: F401
from test_runtime_attribution import fixture_request


def test_no_partial_document_write(tmp_path):
    store = ListeningIdentityStore(tmp_path)
    prefix = "Ω" * 4000
    store.path.write_text(prefix + "one")
    status = store.status()
    store.path.write_text(prefix + "two")
    with pytest.raises(ListeningIdentityConflict):
        store.save(prefix, expected_sha256=status["sha256"])
    with pytest.raises(ListeningIdentityConflict):
        store.save(prefix)
    assert store.path.read_text() == prefix + "two"
    assert (
        status["document_sha256"]
        == hashlib.sha256((prefix + "one").encode()).hexdigest()
    )
    assert status["document_sha256"] != store.status()["document_sha256"]
    assert status["sha256"] == store.status()["sha256"]


def test_refused_delivery():
    client = DeliveryClient("http://127.0.0.1:8766")
    with patch.object(
        client,
        "call",
        return_value={
            "contract": "oida/gateway/v0.6",
            "status": "complete",
            "outcome": "refused",
            "listening_event": None,
        },
    ):
        receipt = client.listen("unused", "test")
    assert receipt["outcome"] == "refused" and receipt["owner_event_id"] is None


def test_private_large_summary_has_reading():
    requested = dict(provider_id="oida_moss", model_id="instruct", deployment_id="alias")
    actual = dict(provider_id="oida_moss", model_id="OpenMOSS-Team/MOSS-Audio-4B-Instruct", deployment_id="local")
    event = dict(
        id="evt",
        pass_provenance=[dict(requested_audio_model=requested, actual_audio_model=actual)],
        privacy_mode="incognito",
        raw_audio_policy="not_stored",
        routes=[dict(summary="音" * 50000)],
        aggregate={str(i): "x" * 9000 for i in range(20)},
    )
    result = compact_listening_result(event)
    assert len(encoded(result)) <= MAX_SUMMARY_BYTES
    assert result["listening_event"]["privacy_mode"] == "incognito"
    assert result["listening_event"]["representation"] == "bounded_excerpt"
    assert result["listening_event"]["pass_provenance"] == event["pass_provenance"]
    assert "音" in str(result) and not result.get("result_reference")


def test_private_transform_and_restart(setup, tmp_path):  # noqa: F811
    client = setup()
    body = dict(
        path=fixture_request(tmp_path)["path"],
        privacy_mode="incognito",
        raw_audio_policy="not_stored",
        remember=False,
    )
    summary = client.post("/gateway/listen", json=body).json()["listening_event"]
    assert client.post("/generation/prompt", json={"event": summary}).status_code == 400
    full = client.post(
        "/gateway/listen", json={**body, "response_mode": "full"}
    ).json()["listening_event"]
    transformed = client.post("/generation/prompt", json={"event": full})
    assert transformed.status_code == 200 and transformed.json()["persistent"] is False
    for event in (summary, full, {**full, "privacy_mode": "session"}, {"id": "fake"}):
        assert client.post("/memory/remember", json={"event": event}).status_code in (
            400,
            409,
            423,
        )
    assert (
        client.post(
            "/generation/prompt", json={"event": {**full, "privacy_mode": "session"}}
        ).status_code
        == 409
    )
    reopened = setup()
    assert reopened.get("/generation/history").json()["record_count"] == 0
    assert full["id"] not in str(reopened.get("/background/status").json())
    assert not list(tmp_path.rglob("trace_*.json"))


def test_each_http_owner_has_its_own_mcp_lifespan(setup):  # noqa: F811
    for _ in range(2):
        with setup() as client:
            assert client.get("/health").json()["ok"]
            response = client.post(
                "/mcp/",
                headers={"host": "127.0.0.1:8765", "accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert response.status_code == 200, response.text
            assert "oida_listen" in [
                row["name"] for row in response.json()["result"]["tools"]
            ]


def test_inspections_drop_after_exception_and_detect_replaced_files(tmp_path):
    import os

    import numpy as np
    import soundfile as sf
    from oida import dsp

    path = tmp_path / "private.wav"
    sf.write(path, np.zeros(16000), 16000)
    stamp = path.stat().st_mtime_ns
    with patch.object(dsp, "_inspect_path_uncached", wraps=dsp._inspect_path_uncached) as read:
        with pytest.raises(RuntimeError), dsp.inspection_scope():
            cache = dsp._INSPECT_CACHE.get()
            first = dsp.inspect_path(path)
            assert first["features"]["digitalSilence"]
            assert dsp.inspect_path(path) == first and read.call_count == 1
            replacement = tmp_path / "new.wav"
            sf.write(replacement, np.full(16000, 0.1), 16000)
            os.utime(replacement, ns=(stamp, stamp))
            replacement.replace(path)
            assert dsp.inspect_path(path)["sha256"] != first["sha256"]
            assert read.call_count == 2
            raise RuntimeError("cancel")
        assert not cache and dsp._INSPECT_CACHE.get() is None
        with dsp.inspection_scope():
            assert not dsp.inspect_path(path)["features"]["digitalSilence"]
            assert read.call_count == 3


def test_digital_silence_requires_complete_coverage(tmp_path, monkeypatch):
    import numpy as np
    import soundfile as sf
    from oida import dsp

    path = tmp_path / "late.wav"
    samples = np.zeros(32000)
    samples[-1] = 0.5
    sf.write(path, samples, 16000)
    monkeypatch.setattr(dsp, "HEAVY_ANALYSIS_MAX_SECONDS", 1)
    assert "digitalSilence" not in dsp.inspect_path(path)["features"]
