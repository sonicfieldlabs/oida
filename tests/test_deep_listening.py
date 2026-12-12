import base64
import hashlib
import sys
import pytest
import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient
from oida.server import create_app


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("OIDA_DEEP_MOCK", "1")
    monkeypatch.setenv("OIDA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "library"))
    path = tmp_path / "field.wav"
    sf.write(path, np.sin(np.arange(8 * 44100) * 0.05) * 0.1, 44100)
    return TestClient(create_app(profile="stub"), base_url="http://127.0.0.1"), str(
        path
    )


def test_perch_tail_overlap_no_claim(fixture):
    client, path = fixture
    before = "tensorflow" in sys.modules
    for endpoint in ("/bioacoustics", "/events"):
        response = client.post(
            endpoint,
            json=dict(
                path=path,
                specialist="bioacoustics",
                deployment="mock-perch-v2",
                hop_seconds=2,
            ),
        )
        assert response.status_code == 200, response.text
        lane = response.json()["listening_event"]["specialist_evidence"][0]
        assert lane["status"] == "complete", lane
        evidence = lane["evidence"]
        assert evidence["evidence_kind"] == "undetermined"
        assert evidence["view"]["sample_rate_hz"] == 32000
        windows = evidence["result"]["windows"]
        assert [(w["start_seconds"], w["end_seconds"]) for w in windows] == [
            (0, 5),
            (2, 7),
            (4, 8),
        ]
        assert all(not w["taxa"] for w in windows)
    assert before == ("tensorflow" in sys.modules)


def test_deep_receipt_and_unavailable(fixture):
    client, path = fixture
    req = dict(
        path=path,
        route_preset="signal",
        response_mode="full",
        remember=True,
        specialist_tasks=["music_flamingo"],
        specialist_deployments={"music_flamingo": "mock-music-flamingo-2601"},
    )
    res = client.post("/gateway/listen", json=req)
    assert res.status_code == 200, res.text
    data = res.json()
    lane = data["listening_event"]["specialist_evidence"][0]
    assert lane["status"] == "complete", lane
    assert lane["evidence"]["result"]["mock"]
    assert data["akousma_id"]
    req["specialist_deployments"]["music_flamingo"] = "missing"
    lane = client.post("/gateway/listen", json=req).json()["listening_event"][
        "specialist_evidence"
    ][0]
    assert lane["status"] == "unavailable" and "evidence" not in lane


def test_refusal_precedes_worker_and_handoff(fixture, monkeypatch):
    client, path = fixture
    response = client.put(
        "/covenant",
        json=dict(
            name="short", text="# short\n## rules\n- max window: 0.1 s\n", activate=True
        ),
    )
    assert response.status_code == 200, response.text
    monkeypatch.setattr(
        "oida.specialists.runtime.Specialists.run_worker",
        lambda *args: pytest.fail("Unexpected worker"),
    )
    response = client.post(
        "/qa",
        json=dict(path=path, specialist="audio_flamingo", question="What changed?"),
    )
    assert response.status_code == 200, response.text
    assert (
        response.json()["outcome"] == "refused"
        and response.json()["listening_event"] is None
    )
    response = client.post(
        "/process/handoff",
        json=dict(
            operation="enhance",
            source=path,
            seconds=4,
            grant="derive-and-retain",
            request_id="blocked",
            sha256="0" * 64,
        ),
    )
    assert response.json()["outcome"] == "refused"


def test_omni_binds_visual_permission_and_content(fixture, tmp_path, monkeypatch):
    client, path = fixture
    monkeypatch.setenv("OIDA_VISUAL_ROOT", str(tmp_path))
    image = tmp_path / "frame.png"
    image.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
    )
    sha = hashlib.sha256(image.read_bytes()).hexdigest()
    visual = dict(path=str(image), kind="image", sha256=sha)
    req = dict(
        path=path,
        visual=visual,
        question="What changes?",
        specialist="omni_3b",
        deployment="mock-qwen25-omni-3b",
    )
    assert client.post("/qa", json=req).status_code == 422
    visual["consent"] = True
    response = client.post("/qa", json=req)
    assert response.status_code == 200, response.text
    lane = response.json()["listening_event"]["specialist_evidence"][0]
    assert lane["evidence"]["result"]["visual_sha256"] == sha
    assert str(image) not in str(lane)
    image.write_bytes(b"changed")
    lane = client.post("/qa", json=req).json()["listening_event"][
        "specialist_evidence"
    ][0]
    assert lane["status"] != "complete"


def test_listing_and_adaptive_decisions_share_the_listening_contract(fixture):
    from oida.routes.models import GatewayListenRequest
    from oida.situated_listener import Move

    client, _ = fixture
    options = client.get("/listening/options").json()
    registry = options["specialist_registry"]
    assert registry["max_tasks"] == 3 and len(registry["tasks"]) == 9
    assert "aesthetics" in registry["evaluations"] and "aesthetics" not in registry["tasks"]
    choices = Move.model_json_schema()["properties"]["analysis_tasks"]["anyOf"][0]
    gateway = GatewayListenRequest.model_json_schema()["properties"]["specialist_tasks"]
    assert choices["maxItems"] == gateway["maxItems"] == 3
    assert choices["items"]["enum"] == gateway["items"]["enum"] == registry["tasks"]
    perch = next(item for item in options["specialist_tasks"] if item["id"]=="bioacoustics")
    row = next(d for d in perch["deployments"] if d["id"]=="mock-perch-v2")
    assert row["simulated"] and not row["validated"]
    assert row["revision"] and row["measured_peak_memory_mib"] == 256
