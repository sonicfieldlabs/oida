"""Regression tests for Oída 0.19.0 routing, sovereignty, Jev, and engine fixes."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from oida import audio_decisions
from oida.config import load_config
from oida.engine import FallbackEngine, build_engine
from oida.engine_base import EngineResult, EngineUnavailable, MossEngine
from oida.engine_mps import ThinkingBudget, repeating_tail, split_reasoning
from oida.pass_provenance import WeightHashCache
from oida.reasoning.contracts import ReasoningSettings
from oida.reasoning.resources import resource_assessment
from oida.reporting import prepare_report_bindings, report
from oida.routing.akouo_decider import AkouoDecisionProvider
from oida.routing.contracts import DecisionQuestion, RoutingSettings
from oida.routing.jobs import DecisionQueue
from oida.routing.service import NON_EXECUTABLE_ARGUMENTS, admission_blockers, routing_router
from oida.routing.typesafe import (
    PINNED_MODEL,
    TypesafeDecisionProvider,
    _post_json,
    external_state,
)
from test_reasoning_workspace import workspace as workspace  # noqa: F401,F811

ROOT = Path(__file__).resolve().parents[1]


def _write_wav(path: Path, amplitude: float = 0.2, seconds: float = 1.0) -> Path:
    rate = 16_000
    t = np.arange(int(rate * seconds)) / rate
    sf.write(path, (amplitude * np.sin(2 * np.pi * 440 * t)).astype(np.float32), rate)
    return path


def _load_jev_worker():
    spec = importlib.util.spec_from_file_location("jev_worker_p2", ROOT / "scripts" / "jev_worker.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- 1. Routing & Admission --------------------------------------------------


def test_audio_route_is_admitted_as_non_executable_argument():
    assert "audio_route" in NON_EXECUTABLE_ARGUMENTS
    from tests.test_listening_circuit import candidates

    audio = {
        "kind": "environment",
        "confidence": 0.91,
        "preset": "field",
        "primary_ear": "ecological-posthuman-listening",
        "model": "qwen-audio-3.1-jev-tiny",
        "evidence_status": "inferred",
    }
    circuit = {"source_key": "here", "layer": "general", "depth": 0, "max_depth": 2}
    context = {
        "evidence": [{"kind": "transcript", "ref": "event:e1:t", "value": "music music music"}],
        "candidates": candidates(),
        "allowed_actions": ["continue", "generate", "relisten", "stop", "switch_source"],
        "akouo_route": {"primary": "undetermined", "secondary": [], "correctives": []},
        "host_context": {"circuit": circuit},
        "audio_route": audio,
        "subject_generated": False,
    }
    proposal = AkouoDecisionProvider().decide(context)
    assert proposal.arguments["audio_route"] == audio
    assert admission_blockers(context, proposal) == []


def test_akouo_decider_guards_speech_mode_and_ear_when_disallowed():
    circuit = {
        "source_key": "here",
        "layer": "general",
        "depth": 0,
        "max_depth": 2,
        "allow_speech_content": False,
    }
    context = {
        "evidence": [],
        "candidates": [
            {
                "id": "relisten_speech",
                "action": "relisten",
                "description": "Speech mode",
                "arguments": {"listening_mode": "speech"},
            },
            {
                "id": "relisten_voice_ear",
                "action": "relisten",
                "description": "Voice ear",
                "arguments": {"listening_mode": "voice-speech-listening"},
            },
            {"id": "stop", "action": "stop", "description": "Stop", "arguments": {}},
        ],
        "allowed_actions": ["relisten", "stop"],
        "akouo_route": {
            "primary": "voice-speech-listening",
            "secondary": [],
            "correctives": [],
        },
        "host_context": {"circuit": circuit},
        "subject_generated": False,
    }
    proposal = AkouoDecisionProvider().decide(context)
    assert proposal.action == "stop"


def test_akouo_router_is_deterministic_under_zero_cost_cap(workspace, monkeypatch):  # noqa: F811
    from fastapi import FastAPI

    monkeypatch.setattr(workspace, "validate_selection", lambda req: None)
    app = FastAPI()
    app.include_router(routing_router(workspace, lambda req: None))
    client = TestClient(app)
    body = {
        "request_id": "req-akouo-cost-0",
        "chain_id": "chain-1",
        "record_id": "akm_one",
        "allowed_actions": ["stop", "continue"],
        "settings": RoutingSettings(
            enabled=True,
            provider_id="akouo",
            allowed_actions=["stop", "continue"],
            limits={"max_cost_usd": 0.0},
        ).model_dump(mode="json"),
    }
    resp = client.post("/routing/decide", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["provider_id"] == "akouo"


# --- 2. TypeSafe Provider, External Audio Route Opt-In & DecisionQueue -------


def test_typesafe_probe_dynamic_question_and_opt_in_audio_route():
    p_no_key = TypesafeDecisionProvider("https://api.typesafe.ai", lambda: None)
    probed = p_no_key.probe()
    assert probed["credential_configured"] is False
    assert probed["available"] is False

    seen_bodies = []

    def transport(base, path, key, body, **kwargs):
        seen_bodies.append(body)
        return {
            "model": PINNED_MODEL,
            "answers": {
                "custom_qid": {
                    "type": "choice",
                    "choice": "stop",
                    "probabilities": {"stop": 0.9, "abstain": 0.1},
                    "confidence": 0.9,
                }
            },
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }

    p = TypesafeDecisionProvider(
        "https://api.typesafe.ai", lambda: "test-key", transport=transport
    )
    assert p.probe()["credential_configured"] is True

    ctx = {
        "goal": "Pick move",
        "candidates": [{"id": "stop", "action": "stop", "description": "Stop", "arguments": {}}],
        "allowed_actions": ["stop"],
        "evidence": [],
        "remaining": {},
        "subject_generated": False,
        "audio_route": {
            "kind": "music",
            "confidence": 0.87,
            "primary_ear": "musical-aesthetic-listening",
            "model": "qwen-audio-3.1-jev-tiny",
            "answers": {"speech": {"noul": 0.02}},
            "local_path": "/secret/path.wav",
        },
    }
    q = DecisionQuestion(
        id="custom_qid",
        kind="choice",
        instructions="Choose.",
        criteria={"stop": "Stop", "abstain": "Abstain"},
    )
    # Default strips audio_route
    default_settings = RoutingSettings(enabled=True, provider_id="typesafe")
    prop = p.decide(ctx, [q], default_settings)
    assert not prop.abstained and prop.action == "stop"
    assert "audio_route" not in seen_bodies[-1]["state"]

    # Opt-in forwards ONLY sanitized {kind, confidence, primary_ear}
    opt_in = RoutingSettings(
        enabled=True, provider_id="typesafe", allow_external_audio_route=True
    )
    prop2 = p.decide(ctx, [q], opt_in)
    assert not prop2.abstained
    forwarded = seen_bodies[-1]["state"]["audio_route"]
    assert forwarded == {
        "kind": "music",
        "confidence": 0.87,
        "primary_ear": "musical-aesthetic-listening",
    }
    assert "/secret/path.wav" not in json.dumps(seen_bodies[-1]["state"])
    assert "audio_route" not in external_state(ctx)


def test_typesafe_post_json_safe_inside_running_event_loop(monkeypatch):
    import httpx

    class _FakeResponse:
        status_code = 200
        headers = {"content-type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_bytes(self):
            yield b'{"ok": true}'

    class _FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def stream(self, method, url, content=None, headers=None):
            return _FakeResponse()

    monkeypatch.setattr(httpx, "Client", _FakeClient)

    async def call_inside_loop():
        return _post_json("https://api.typesafe.ai", "/v1/systemone", "k", {"a": 1})

    result = asyncio.run(call_inside_loop())
    assert result == {"ok": True}


def test_decision_queue_wakes_promptly_on_condition(tmp_path):
    from oida.owner_journal import OwnerJournal

    journal = OwnerJournal(tmp_path / "journal.sqlite3")
    queue = DecisionQueue(journal, lambda payload: {"status": "complete", "action": "stop"})
    try:
        t0 = time.perf_counter()
        payload = {
            "request_id": "wake-fast",
            "chain_id": "c1",
            "settings": {"limits": {"deadline_seconds": 30}},
        }
        queue.submit(payload)
        res = queue.wait("wake-fast")
        elapsed = time.perf_counter() - t0
        assert res["action"] == "stop"
        assert elapsed < 0.5
    finally:
        queue.close()


# --- 3. Covenant Gate 1 Ordering, Redaction & Remember Location --------------


def test_covenant_gate1_and_sha_run_before_jev_and_location_persists(monkeypatch, tmp_path):
    from oida.server import create_app

    jev_calls = []

    def fake_decide(path, *, allow_speech=False):
        jev_calls.append((str(path), allow_speech))
        return {
            "contract": "oida/audio-route/v1",
            "requested": "auto",
            "status": "decided",
            "evidence_status": "inferred",
            "allow_speech": allow_speech,
            "kind": "speech",
            "confidence": 0.95,
            "preset": "voice" if allow_speech else "basic",
            "primary_ear": "voice-speech-listening" if allow_speech else None,
            "model": "qwen-audio-3.1-jev-tiny",
            "answers": {
                "speech": {"type": "noul", "noul": 0.95},
                "kind": {"type": "choice", "choice": "speech", "probabilities": {"speech": 0.9, "noise": 0.1}},
            },
        }

    monkeypatch.setattr(audio_decisions, "decide_route", fake_decide)
    env = {
        "HMM_DATA_DIR": str(tmp_path / "oida"),
        "HMM_AUDIO_DIR": str(tmp_path / "audio"),
        "AKOUSMATA_PATH": str(tmp_path / "akousmata"),
        "AKOUSMATA_WATCHER": "0",
    }
    with patch.dict(os.environ, env, clear=False):
        client = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
        wav = _write_wav(tmp_path / "clip.wav")

        # 1) expected_source_sha256 mismatch stops BEFORE Jev
        bad_sha = client.post(
            "/listen-event",
            json={"path": str(wav), "route_preset": "auto", "expected_source_sha256": "0" * 64},
        )
        assert bad_sha.status_code == 400
        assert jev_calls == []

        # 2) Covenant Gate 1 refusal (source & require_consent) stops BEFORE Jev
        cov_text = (
            "# strict\ncovenant: strict/1\n## rules\n"
            "- do not listen: system output\n"
            "- require consent: capture\n"
            "- ignore: speech\n"
            "- do not retain: raw audio\n"
            "- coarsen: location to 1 km\n"
        )
        client.put("/covenant", json={"name": "strict", "text": cov_text, "activate": True})

        refused_src = client.post(
            "/listen-event",
            json={"path": str(wav), "route_preset": "auto", "source_type": "system_output", "consent_granted": True},
        )
        assert refused_src.status_code == 423
        assert jev_calls == []

        refused_consent = client.post(
            "/listen-event",
            json={"path": str(wav), "route_preset": "auto", "source_type": "file"},
        )
        assert refused_consent.status_code == 423
        assert jev_calls == []

        # 3) With consent granted: Jev receives allow_speech=False even on auto-speech,
        # speech details are redacted from audio_route, do_not_retain:raw-audio applies
        # to file sources, and remembered Akousma keeps coarsened location!
        ok = client.post(
            "/gateway/listen",
            json={
                "path": str(wav),
                "route_preset": "auto-speech",
                "source_type": "file",
                "consent_granted": True,
                "remember": True,
                "location": {"lat": 6.24421, "lon": -75.58123, "source": "gps"},
                "response_mode": "full",
            },
        )
        assert ok.status_code == 200, ok.text
        data = ok.json()
        assert len(jev_calls) == 1 and jev_calls[0][1] is False
        event = data["listening_event"]
        assert event["audio_route"]["preset"] == "basic"
        assert event["audio_route"]["primary_ear"] is None
        assert event["audio_route"].get("withheld") is True
        assert "speech" not in (event["audio_route"].get("answers") or {})
        assert "do_not_retain:raw-audio" in event["covenant"]["rules_applied"]
        assert event["raw_audio_policy"] == "not_stored"

        import akousma

        store = akousma.AkousmataStore(tmp_path / "akousmata")
        try:
            rec = store.get(data["akousma_id"])
            assert rec.get("location") is not None
            assert rec["location"]["accuracy_m"] >= 1000.0
        finally:
            store.close()


# --- 4. Audio Decisions Silence Gate, choose() & Jev Worker ------------------


def test_silence_pregate_routes_near_silence_without_calling_jev(monkeypatch, tmp_path):
    monkeypatch.setenv("OIDA_AUDIO_DECISIONS_URL", "http://127.0.0.1:5196")
    called = []
    monkeypatch.setattr(audio_decisions, "_request", lambda *a, **k: called.append(a))

    silent = _write_wav(tmp_path / "silent.wav", amplitude=1e-4)
    block = audio_decisions.decide_route(silent, allow_speech=True)
    assert called == []
    assert block["status"] == "decided"
    assert block["evidence_status"] == "measured"
    assert block["kind"] == "silence"
    assert block["preset"] == "signal"
    assert block["primary_ear"] == "signal-inspection-listening"

    # choose() when speech is detected and allow_speech=False must not request voice ear
    chosen = audio_decisions.choose(
        {"speech": {"type": "noul", "noul": 0.99}, "kind": {"type": "choice", "probabilities": {"speech": 0.9}}},
        allow_speech=False,
    )
    assert chosen["preset"] == "basic"
    assert chosen["primary_ear"] is None


def test_disabling_audio_decisions_triggers_unload(monkeypatch, tmp_path):
    from oida.server import create_app

    unloaded = []
    monkeypatch.setattr(audio_decisions, "unload_model", lambda: unloaded.append(True) or True)
    env = {
        "HMM_DATA_DIR": str(tmp_path / "oida"),
        "HMM_AUDIO_DIR": str(tmp_path / "audio"),
        "AKOUSMATA_PATH": str(tmp_path / "akousmata"),
        "AKOUSMATA_WATCHER": "0",
    }
    with patch.dict(os.environ, env, clear=False):
        client = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
        resp = client.put("/listening/audio-decisions", json={"enabled": False})
        assert resp.status_code == 200
        assert unloaded == [True]


def test_jev_worker_device_selection_encoder_cache_and_unload():
    torch = pytest.importorskip("torch")
    worker = _load_jev_worker()

    fake_cuda = SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: True),
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: True)),
    )
    assert worker.select_device(fake_cuda) == "cuda"

    fake_mps = SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: False),
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: True)),
    )
    assert worker.select_device(fake_mps) == "mps"

    fake_cpu = SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: False),
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False)),
    )
    assert worker.select_device(fake_cpu) == "cpu"

    # Encoder cache reuses output across questions with identical input features
    calls = []

    class _FakeEncoder:
        def forward(self, x):
            calls.append(x.shape)
            return x * 2.0

    fake_model = SimpleNamespace(audio_tower=_FakeEncoder())
    feat = torch.ones((1, 4, 8))
    with worker._cached_audio_encoder(fake_model, torch):
        o1 = fake_model.audio_tower.forward(feat)
        o2 = fake_model.audio_tower.forward(feat.clone())
        o3 = fake_model.audio_tower.forward(feat + 1.0)
    assert len(calls) == 2
    assert torch.equal(o1, o2)
    assert not torch.equal(o1, o3)

    # HTTP /unload endpoint invokes jev.unload() and updates /health
    class _StubJev:
        device = "cpu"
        loaded = True

        def unload(self):
            self.loaded = False
            return True

    stub = _StubJev()
    server = worker.serve(stub, [ROOT], 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        h1 = audio_decisions._request(base + "/health", None, 2.0)
        assert h1["loaded"] is True
        res = audio_decisions._request(base + "/unload", {}, 2.0)
        assert res == {"unloaded": True, "loaded": False}
        h2 = audio_decisions._request(base + "/health", None, 2.0)
        assert h2["loaded"] is False
    finally:
        server.shutdown()
        server.server_close()


# --- 5. Engine, RepetitionStop, ThinkingBudget, Music Residency & Cache ------


def test_repeating_tail_does_not_abort_early_before_longer_period():
    # Length 48: period=5 needs span=50 (>48), period=6 needs span=48 (exact!)
    unit = [10, 20, 30, 40, 50, 60]
    assert repeating_tail(unit * 8) == 6


def test_thinking_budget_never_retriggers_after_closing():
    torch = pytest.importorskip("torch")
    # close_ids = [10 ("\n"), 20 ("</think>"), 30 ("\n\n")]
    closer = ThinkingBudget(prompt_length=2, budget=3, close_ids=[10, 20, 30])
    scores = torch.zeros((1, 100))

    # Spend budget (3 thinking tokens) -> forces 10, then 20, then 30
    s1 = closer(torch.tensor([[1, 2, 5, 6, 7]]), scores.clone())
    assert int(s1.argmax()) == 10
    s2 = closer(torch.tensor([[1, 2, 5, 6, 7, 10]]), scores.clone())
    assert int(s2.argmax()) == 20
    s3 = closer(torch.tensor([[1, 2, 5, 6, 7, 10, 20]]), scores.clone())
    assert int(s3.argmax()) == 30
    # Complete close sequence -> marks closed=True and leaves scores untouched
    s4 = closer(torch.tensor([[1, 2, 5, 6, 7, 10, 20, 30]]), scores.clone())
    assert torch.equal(s4, scores) and closer.closed is True
    # Model writes an answer token and then a newline (10) -> must NOT force 20!
    s5 = closer(torch.tensor([[1, 2, 5, 6, 7, 10, 20, 30, 42, 10]]), scores.clone())
    assert torch.equal(s5, scores)


def test_split_reasoning_handles_repetition_stop_without_leaking_trace():
    trace, answer = split_reasoning("looping thoughts looping thoughts", thinking=True, stop="repetition")
    assert trace == "looping thoughts looping thoughts"
    assert answer == ""


def test_single_resident_music_preset_coalesces_caption_onto_thinking_and_pair_mode(tmp_path):
    wav = _write_wav(tmp_path / "song.wav")

    class _RecordingEngine(MossEngine):
        profile = "mac-mps"

        def __init__(self, resident_mode: str):
            self.config = SimpleNamespace(
                resident_mode=resident_mode,
                instruct_model="/models/MOSS-Audio-4B-Instruct",
                thinking_model="/models/MOSS-Audio-4B-Thinking",
            )
            self.seen_kinds: list[str] = []

        def generate(self, audio_path, prompt, settings, thinking_budget=None):
            self.seen_kinds.append(settings.model_kind)
            return EngineResult(
                text="Steady rhythm with warm acoustic guitar.",
                model=self.config.thinking_model if settings.model_kind == "music" else self.config.instruct_model,
                profile=self.profile,
                settings=settings,
            )

        def prepare_input_binding(self, audio_path, model_kind="instruct"):
            return {"status": "unknown", "kind": model_kind}

        def runtime_status(self):
            return {}

    single = _RecordingEngine("single")
    report(single, str(wav), passes=["music", "caption"])
    assert single.seen_kinds == ["music", "music"]
    bindings = prepare_report_bindings(single, str(wav), ["music", "caption"], {"durationSeconds": 1.0}, 60.0)
    assert list(bindings) == ["music"]

    pair = _RecordingEngine("pair")
    report(pair, str(wav), passes=["music", "caption"])
    assert pair.seen_kinds == ["instruct", "music"]

    assessment = resource_assessment(ReasoningSettings(), resident_mode="pair")
    assert assessment["resident_mode"] == "pair"


def test_fallback_engine_shares_lock_and_evicts_primary_under_single_residency(monkeypatch):
    monkeypatch.setenv("OIDA_MOSS_BACKUP_MODEL", "/models/backup")
    cfg = load_config(profile="mac-mps")
    built = build_engine(cfg)
    assert isinstance(built, FallbackEngine)
    assert built.primary._lock is built.fallback._lock

    cleared = []

    class _FakePrimary(MossEngine):
        profile = "mac-mps"
        config = SimpleNamespace(resident_mode="single")
        _lock = threading.Lock()

        def _clear_loaded_models(self, except_model=None):
            cleared.append(except_model)

        def generate(self, *args, **kwargs):
            raise EngineUnavailable("primary failed")

        def runtime_status(self):
            return {}

    class _FakeFallback(MossEngine):
        profile = "mac-mps"

        def generate(self, audio_path, prompt, settings, thinking_budget=None):
            return EngineResult(text="backup ok", model="backup", profile="mac-mps", settings=settings)

        def runtime_status(self):
            return {}

    fb = FallbackEngine(_FakePrimary(), _FakeFallback(), backup_model="backup")
    from oida.recipes import INSTRUCT_CAPTION

    res = fb.generate("/tmp/a.wav", "p", INSTRUCT_CAPTION)
    assert res.text == "backup ok"
    assert cleared == [None]


def test_weight_hash_cache_reuses_and_invalidates_on_change(tmp_path):
    target = tmp_path / "weights.bin"
    target.write_bytes(b"version-1")
    cache = WeightHashCache(None)
    h1 = cache.digest(target)
    h2 = cache.digest(target)
    assert h1 == h2
    target.write_bytes(b"version-2-modified")
    h3 = cache.digest(target)
    assert h3 != h1
