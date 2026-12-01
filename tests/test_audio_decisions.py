"""An audio decision model chooses a listening's route before MOSS hears it (route "auto")."""

import importlib.util
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from oida import audio_decisions
from oida.audio_decisions import choose, context_view, decide_route
from oida.routing.akouo_decider import AkouoDecisionProvider
from oida.routing.contracts import DecisionContext
from oida.routing.service import account_route

ROOT = Path(__file__).resolve().parents[1]


def answers(spoken, **kinds):
    return {"speech": {"type": "noul", "noul": spoken}, "kind": {"type": "choice", "probabilities": kinds}}


def test_the_route_follows_what_the_audio_is_and_only_a_confident_answer_chooses():
    assert choose(answers(0.04, environment=0.91, noise=0.05), allow_speech=False)["preset"] == "field"
    assert choose(answers(0.06, music=0.76), allow_speech=False)["preset"] == "music"
    tone = choose(answers(0.05, tone=0.82, noise=0.1), allow_speech=False)
    assert (tone["preset"], tone["primary_ear"]) == ("signal", "signal-inspection-listening")
    # Less than confident: the general route, said so.
    unsure = choose(answers(0.15, environment=0.49, noise=0.3), allow_speech=False)
    assert unsure["preset"] == "basic" and "not confident" in unsure["reason"]


def test_speech_takes_the_speech_route_only_where_it_is_allowed():
    allowed = choose(answers(0.99, speech=0.56), allow_speech=True)
    assert (allowed["kind"], allowed["preset"]) == ("speech", "voice")
    kept = choose(answers(0.99, noise=0.41), allow_speech=False)
    assert kept["preset"] == "basic" and "not allowed" in kept["reason"]
    # The choice alone never sends speech to the speech route; the speech answer does.
    assert choose(answers(0.3, speech=0.9), allow_speech=True)["preset"] == "basic"


def test_a_missing_or_silent_model_leaves_the_general_route_and_says_why(monkeypatch, tmp_path):
    monkeypatch.delenv("OIDA_AUDIO_DECISIONS_URL", raising=False)
    block = decide_route(tmp_path / "a.wav")
    assert (block["status"], block["preset"]) == ("unconfigured", "basic")
    monkeypatch.setenv("OIDA_AUDIO_DECISIONS_URL", "http://127.0.0.1:9")
    block = decide_route(tmp_path / "a.wav", timeout=0.5)
    assert (block["status"], block["preset"]) == ("unavailable", "basic")
    # Only this computer is ever asked.
    monkeypatch.setenv("OIDA_AUDIO_DECISIONS_URL", "http://model.example:5196")
    assert audio_decisions.configured_url() is None


def test_a_decision_is_recorded_whole_and_read_by_deciders_without_the_answers(monkeypatch, tmp_path):
    monkeypatch.setenv("OIDA_AUDIO_DECISIONS_URL", "http://127.0.0.1:5196")
    sent = []

    def request(url, body, timeout):
        sent.append((url, body))
        return {"model": "qwen-audio-3.1-jev-tiny", "device": "mps", "answers": answers(0.05, music=0.8)}

    monkeypatch.setattr(audio_decisions, "_request", request)
    block = decide_route(tmp_path / "a.wav")
    assert block["status"] == "decided" and block["preset"] == "music" and block["evidence_status"] == "inferred"
    assert sent[0][0].endswith("/decide") and [q["id"] for q in sent[0][1]["questions"]] == ["speech", "kind"]
    view = context_view(block)
    assert view == {"kind": "music", "confidence": 0.8, "preset": "music",
                    "primary_ear": "musical-aesthetic-listening", "model": "qwen-audio-3.1-jev-tiny",
                    "evidence_status": "inferred"}  # fmt: skip
    assert context_view({**block, "status": "unavailable"}) is None


def test_the_worker_checks_every_request_before_it_touches_the_model(tmp_path):
    spec = importlib.util.spec_from_file_location("jev_worker", ROOT / "scripts" / "jev_worker.py")
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    audio = tmp_path / "in" / "a.wav"
    audio.parent.mkdir()
    audio.write_bytes(b"RIFF")
    ok = {"audio": str(audio), "questions": audio_decisions.QUESTIONS}
    assert worker.checked_request(ok, [audio.parent])[0] == audio.resolve()
    for wrong, message in (
        ({**ok, "audio": "/etc/hosts"}, "outside the allowed roots"),
        ({**ok, "audio": "a.wav"}, "absolute"),
        ({**ok, "questions": []}, "questions"),
        ({**ok, "questions": [{**audio_decisions.QUESTIONS[1], "criteria": {"one": None}}]}, "criteria"),
        ({**ok, "questions": [{**audio_decisions.QUESTIONS[0], "task": "generate"}]}, "task"),
        ({**ok, "extra": 1}, "audio and questions only"),
    ):
        with pytest.raises(ValueError, match=message):
            worker.checked_request(wrong, [audio.parent])


def _tone(path: Path) -> Path:
    rate = 16_000
    t = np.arange(rate) / rate
    sf.write(path, (0.2 * np.sin(2 * np.pi * 440 * t)).astype(np.float32), rate)
    return path


def test_an_auto_listening_takes_the_decided_route_and_keeps_the_decision_on_its_event(monkeypatch):
    from oida.server import create_app

    def decided(path, *, allow_speech):
        return {"contract": "oida/audio-route/v1", "requested": "auto", "status": "decided",
                "evidence_status": "inferred", "allow_speech": allow_speech, "kind": "tone",
                "confidence": 0.9, "preset": "signal", "primary_ear": "signal-inspection-listening",
                "model": "qwen-audio-3.1-jev-tiny", "answers": answers(0.02, tone=0.9)}  # fmt: skip

    monkeypatch.setattr(audio_decisions, "decide_route", decided)
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
        "HMM_DATA_DIR": str(Path(tmp) / "oida"), "HMM_AUDIO_DIR": str(Path(tmp) / "audio"),
        "AKOUSMATA_PATH": str(Path(tmp) / "akousmata"), "AKOUSMATA_WATCHER": "0",
    }, clear=False):  # fmt: skip
        client = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
        path = _tone(Path(tmp) / "tone.wav")
        result = client.post("/gateway/listen", json={"path": str(path), "route_preset": "auto",
                                                      "remember": False, "response_mode": "full"})  # fmt: skip
        assert result.status_code == 200, result.text
        event = result.json()["listening_event"]
        assert event["audio_route"]["preset"] == "signal" and event["audio_route"]["allow_speech"] is False
        assert event["audio_route"]["requested"] == "auto"
        speaking = client.post("/gateway/listen", json={"path": str(path), "route_preset": "auto-speech",
                                                        "remember": False, "response_mode": "full"}).json()  # fmt: skip
        assert speaking["listening_event"]["audio_route"]["allow_speech"] is True
        # The decided route ran: measured DSP only, no model pass.
        presets = {r["structured"].get("route_preset") for r in event["routes"]}
        assert presets == {"signal"}
        assert all(r["structured"]["akouo_output"]["apparatus"]["model_ids"] == ["dsp-only"] for r in event["routes"])
        remembered = client.post("/gateway/listen", json={"path": str(path), "route_preset": "auto",
                                                          "remember": True, "source_type": "live_input",
                                                          "response_mode": "full"}).json()  # fmt: skip
        import akousma

        from oida.routing.service import detached, retained_event

        record = akousma.AkousmataStore(Path(tmp) / "akousmata").get(remembered["akousma_id"])
        assert akousma.validation_errors(record) == []
        # The record keeps the decision, and a decider reads its view of it, without the answers.
        assert retained_event(detached(record))["audio_route"] == {
            "kind": "tone", "confidence": 0.9, "preset": "signal",
            "primary_ear": "signal-inspection-listening", "model": "qwen-audio-3.1-jev-tiny",
            "evidence_status": "inferred",
        }  # fmt: skip
        options = client.get("/listening/options").json()
        assert options["audio_decisions"]["configured"] is False
        assert "auto" not in [p["id"] for p in options["route_presets"]]
    monkeypatch.setenv("OIDA_AUDIO_DECISIONS_URL", "http://127.0.0.1:9")
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
        "HMM_DATA_DIR": str(Path(tmp) / "oida"), "HMM_AUDIO_DIR": str(Path(tmp) / "audio"),
        "AKOUSMATA_PATH": str(Path(tmp) / "akousmata"), "AKOUSMATA_WATCHER": "0",
    }, clear=False):  # fmt: skip
        offered = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1").get("/listening/options").json()
        auto = {p["id"]: p for p in offered["route_presets"] if p["id"].startswith("auto")}
        # Offered while configured, enabled only while the model answers (here it does not).
        assert set(auto) == {"auto", "auto-speech"} and not any(p["enabled_by_default"] for p in auto.values())


def _context(evidence, audio=None, **circuit):
    from tests.test_listening_circuit import candidates

    circuit = {"source_key": "here", "layer": "general", "depth": 0, "max_depth": 2, **circuit}
    value = {
        "evidence": evidence,
        "candidates": candidates(),
        "allowed_actions": ["continue", "generate", "relisten", "stop", "switch_source"],
        "akouo_route": account_route(evidence, DecisionContext(circuit=circuit).circuit),
        "host_context": {"circuit": circuit},
        "subject_generated": False,
    }
    if audio:
        value["audio_route"] = audio
    return value


SPOKEN = [{"kind": "transcript", "ref": "event:e1:t", "value": "music music music"}]
MUSIC = [{"kind": "summary", "ref": "event:e1:summary", "value": "A looped melody over a steady pulse, with a bass drone."}]
FIELD = {"kind": "environment", "confidence": 0.91, "preset": "field", "primary_ear": "ecological-posthuman-listening",
         "model": "qwen-audio-3.1-jev-tiny", "evidence_status": "inferred"}  # fmt: skip


def test_where_the_account_gives_nothing_the_decider_relistens_with_the_ear_the_audio_asked_for():
    plain = AkouoDecisionProvider().decide(_context(SPOKEN))
    assert plain.action in {"continue", "switch_source"}
    guided = AkouoDecisionProvider().decide(_context(SPOKEN, FIELD))
    assert (guided.candidate_id, guided.arguments["layer"]) == ("relisten_route_1", "focused")
    assert guided.arguments["ear"] == "ecological-posthuman-listening"
    assert "audio decision model heard environment" in guided.arguments["reason"]
    # A less than confident answer names no ear.
    unsure = AkouoDecisionProvider().decide(_context(SPOKEN, {**FIELD, "confidence": 0.4}))
    assert unsure.action in {"continue", "switch_source"}


def test_the_audios_ear_comes_first_when_the_focused_reading_is_checked():
    focus = AkouoDecisionProvider().decide(_context(MUSIC, FIELD))
    assert focus.arguments["layer"] == "focused" and focus.arguments["audio_route"]["kind"] == "environment"
    check = AkouoDecisionProvider().decide(_context(MUSIC, FIELD, heard_listening_modes=["music"]))
    assert check.arguments["layer"] == "corrective" and check.arguments["ear"] == "ecological-posthuman-listening"
    assert "the ear the audio asked for" in check.arguments["reason"]


def test_the_owner_turns_audio_decisions_on_off_samples_them_or_keeps_them_as_evidence(monkeypatch, tmp_path):
    from oida.audio_decisions import AudioDecisionSettings, for_listening

    calls = []
    monkeypatch.setattr(audio_decisions, "decide_route",
                        lambda path, *, allow_speech: calls.append(allow_speech) or
                        {"contract": "oida/audio-route/v1", "status": "decided", "preset": "music", "kind": "music",
                         "confidence": 0.8, "primary_ear": "musical-aesthetic-listening", "evidence_status": "inferred"})  # fmt: skip
    settings = AudioDecisionSettings(tmp_path / "audio-decisions.json")
    assert settings.read()["enabled"] is True and settings.read()["every"] == 1
    # A fixed route is not asked unless evidence for every listening is on.
    assert for_listening("basic", "a.wav", settings) is None and calls == []
    auto = for_listening("auto", "a.wav", settings)
    assert (auto["preset"], auto["applied"], calls) == ("music", True, [False])
    assert for_listening("auto-speech", "a.wav", settings)["requested"] == "auto-speech" and calls[-1] is True
    settings.update({"evidence_for_every_listening": True})
    evidence = for_listening("field", "a.wav", settings)
    assert evidence["applied"] is False and evidence["status"] == "decided"
    # One listening in three is asked; the others say so, and an auto route is heard generally.
    settings.update({"every": 3})
    answers = [for_listening("auto", "a.wav", settings)["status"] for _ in range(6)]
    assert answers.count("decided") == 2 and answers.count("not_asked") == 4
    settings.update({"enabled": False})
    off = for_listening("auto", "a.wav", settings)
    assert (off["status"], off["preset"]) == ("off", "basic")
    assert for_listening("field", "a.wav", settings) is None
    for wrong in ({"every": 0}, {"every": True}, {"enabled": "yes"}, {"model": "x"}):
        with pytest.raises(ValueError):
            settings.update(wrong)


def test_the_settings_are_read_and_changed_through_oida(monkeypatch):
    from oida.server import create_app

    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
        "HMM_DATA_DIR": str(Path(tmp) / "oida"), "HMM_AUDIO_DIR": str(Path(tmp) / "audio"),
        "AKOUSMATA_PATH": str(Path(tmp) / "akousmata"), "AKOUSMATA_WATCHER": "0",
    }, clear=False):  # fmt: skip
        client = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
        value = client.get("/listening/audio-decisions").json()
        assert value["settings"]["contract"] == "oida/audio-decision-settings/v1"
        changed = client.put("/listening/audio-decisions", json={"evidence_for_every_listening": True, "every": 2})
        assert changed.status_code == 200, changed.text
        assert changed.json()["settings"]["every"] == 2
        assert client.put("/listening/audio-decisions", json={"every": 0}).status_code == 422
        assert client.get("/listening/options").json()["audio_decisions"]["settings"]["every"] == 2
