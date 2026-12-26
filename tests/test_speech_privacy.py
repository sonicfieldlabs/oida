import hashlib
import json
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from oida import speech_privacy
from oida.engine_base import EngineUnavailable
from oida.server import create_app


@pytest.fixture
def local(tmp_path, monkeypatch):
    for name, directory in (
        ("OIDA_DATA_DIR", "data"),
        ("OIDA_AUDIO_DIR", "audio"),
        ("AKOUSMATA_PATH", "records"),
    ):
        monkeypatch.setenv(name, str(tmp_path / directory))
    monkeypatch.setenv("AKOUSMATA_WATCHER", "0")
    client = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
    response = client.put(
        "/covenant",
        json={
            "name": "room",
            "text": "# Room\ncovenant: room/1\n## rules\n- require speech-free audio\n",
            "activate": True,
        },
    )
    assert response.status_code == 200
    path = tmp_path / "original.wav"
    sf.write(path, np.zeros(16000), 16000, subtype="PCM_16")
    return client, dict(
        path=str(path),
        retain_library_audio=True,
        remember=True,
        route_preset="signal",
        operation_id="inspect",
    )


def test_authorized_control_and_exact_pcm_window(local, monkeypatch):
    client, request = local
    monkeypatch.setattr(speech_privacy, "_has_speech", lambda samples, rate: False)
    path = Path(request["path"])
    sf.write(path, np.sin(np.arange(16000) * 0.08) * 0.2, 16000, subtype="PCM_16")
    response = client.post(
        "/gateway/listen-window",
        json={
            **request,
            "wav_subtype": "PCM_16",
            "seconds": 1.0,
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["outcome"] == "listened"
    capture = result["library_audio"]
    assert capture["status"] == "retained"
    retained = Path(capture["path"])
    assert retained.read_bytes() == path.read_bytes()
    assert sf.info(retained).subtype == "PCM_16"
    assert capture["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    window = capture["file_window"]
    assert window["window_sha256"] == capture["sha256"]
    assert window["loudness"]["integratedLufs"] is not None
    assert (
        json.loads(retained.with_suffix(".wav.json").read_text())["file_window"]
        == window
    )
    assert (
        "require speech-free audio"
        in result["listening_event"]["covenant"]["rules_applied"]
    )


@pytest.mark.parametrize("endpoint", ["/gateway/listen", "/gateway/listen-window"])
@pytest.mark.parametrize(
    "detected,category",
    [
        (True, "withhold_speech_privacy"),
        (None, "detector_unavailable"),
    ],
)
def test_refusal_precedes_storage_and_dispatch(
    local, tmp_path, monkeypatch, endpoint, detected, category
):
    client, request = local
    marker = "private-phrase"

    def detect(samples, rate):
        if detected is None:
            raise ImportError(marker)
        return detected

    def forbidden(*args, **kwargs):
        pytest.fail("refused input reached a writer or model")

    monkeypatch.setattr(speech_privacy, "_has_speech", detect)
    for target in (
        "oida.audio_decisions.for_listening",
        "oida.library_capture.retain_capture",
        "oida.specialists.dispatch.interpret",
        "oida.routes.listening.audio_segment_from_path",
        "oida.routes.listening.TemporaryDirectory",
        "oida.audio_window.TemporaryDirectory",
    ):
        monkeypatch.setattr(target, forbidden)
    response = client.post(
        endpoint,
        json={
            **request,
            "source_label": marker,
            "user_notes": marker,
            "route_preset": "auto-speech",
            "allow_external_audio": True,
            "allow_external_speech": True,
            "passes": ["transcribe", "caption"],
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["outcome"] == "refused" and result["refusal_category"] == category
    assert not any(
        result.get(k) for k in ("library_audio", "listening_event", "perception_report")
    )
    decision = result["route_outcome"]
    assert decision["covenant"]["rules_applied"] == ["require speech-free audio"]
    assert decision["receipt"]["result"] == category
    assert decision["honest_absences"][0]["kind"] == (
        "withheld" if detected else "unavailable"
    )
    assert decision["memory"]["status"] == "retained", decision
    record_id = decision["memory"]["akousma_id"]
    stored = client.get("/owner/records/" + record_id).json()["record"]
    assert stored["auditum"]["route_decisions"][0]["receipt"]["result"] == category
    assert not stored.get("audio") and not stored["auditum"]["listenings"]
    assert marker not in response.text and marker not in json.dumps(stored)
    operation = client.get("/operations/inspect").json()
    assert operation["akousma_id"] == record_id
    assert (
        operation["status"] == "refused" and operation["refusal_category"] == category
    )
    assert list(tmp_path.rglob("*.wav")) == [Path(request["path"])]
    assert not list(tmp_path.rglob("*.part"))


def test_provider_failure_is_not_a_refusal(local, monkeypatch):
    client, request = local
    monkeypatch.setattr(speech_privacy, "_has_speech", lambda *_: False)

    def offline(*args, **kwargs):
        raise EngineUnavailable("provider connection interrupted")

    monkeypatch.setattr("oida.specialists.dispatch.interpret", offline)
    response = client.post("/gateway/listen", json=request)
    assert response.status_code == 503 and "connection interrupted" in response.text
    assert "refusal_category" not in response.json()
    assert client.get("/operations/inspect").json()["status"] == "failed"


def test_unscreened_uploads_and_direct_models_stay_closed(local):
    client, request = local
    assert client.get("/policy/external-file-memory?audio_ms=1000").status_code == 423
    for route in (
        "/inputs/start",
        "/upload",
        "/remote/listen",
        "/live/ingest",
        "/transcribe",
        "/caption",
    ):
        assert client.post(route, json=request).status_code == 423


def test_local_vad_covers_both_channels_and_tail(monkeypatch):
    import sys
    from types import SimpleNamespace

    class Vad:
        def __init__(self, mode):
            pass

        def is_speech(self, frame, rate):
            assert len(frame) == 640 and rate == 16000
            return any(frame)

    monkeypatch.setitem(sys.modules, "webrtcvad", SimpleNamespace(Vad=Vad))
    samples = np.zeros((321, 2))
    samples[-1, 1] = 0.5
    assert speech_privacy._has_speech(samples, 16000)


def test_screening_is_independent_of_router_and_preserves_incognito(local, monkeypatch):
    client, request = local
    monkeypatch.setattr(speech_privacy, "_has_speech", lambda *_: True)
    response = client.post(
        "/gateway/listen",
        json={
            **request,
            "privacy_mode": "incognito",
            "route_preset": "basic",
        },
    )
    assert response.status_code == 200
    decision = response.json()["route_outcome"]
    assert decision["receipt"]["result"] == "withhold_speech_privacy"
    assert decision["memory"]["status"] == "not_requested"


def test_invalid_input_never_counts_as_a_negative_decision():
    with pytest.raises(speech_privacy.SpeechRefusal, match="detector_unavailable"):
        speech_privacy.screen(b"invalid")


def test_router_speech_finding_cannot_fall_back_to_general_listening(
    local, monkeypatch
):
    client, request = local
    monkeypatch.setattr(speech_privacy, "_has_speech", lambda *_: False)
    monkeypatch.setattr(
        "oida.audio_decisions.for_listening",
        lambda *a, **kw: {
            "status": "decided",
            "kind": "speech",
            "preset": "basic",
        },
    )
    response = client.post("/gateway/listen", json={**request, "route_preset": "auto"})
    assert response.json()["refusal_category"] == "withhold_speech_privacy"
    assert not response.json().get("library_audio")


def test_only_the_cleared_snapshot_can_be_retained(local, monkeypatch):
    client, request = local
    path = Path(request["path"])
    initial = path.read_bytes()

    def change_input(samples, rate):
        path.write_bytes(b"changed")
        return False

    monkeypatch.setattr(speech_privacy, "_has_speech", change_input)
    response = client.post("/gateway/listen", json=request)
    assert response.status_code == 200, response.text
    assert Path(response.json()["library_audio"]["path"]).read_bytes() == initial


def test_changed_pcm_window_does_not_get_a_misleading_receipt(tmp_path):
    from oida.library_capture import retain_capture

    path = tmp_path / "input.wav"
    sf.write(path, np.zeros(16000), 16000, subtype="PCM_16")
    expected = hashlib.sha256(path.read_bytes()).hexdigest()
    sf.write(path, np.ones(16000) * 0.1, 16000, subtype="PCM_16")
    result = retain_capture(
        path,
        tmp_path,
        record_id=None,
        event_id="window",
        label="window",
        duration_seconds=1.0,
        source_type="file",
        blocked=False,
        file_window={"window_sha256": expected},
    )
    assert result["status"] == "unavailable"
    assert not list((tmp_path / "library-captures").iterdir())
