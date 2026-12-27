"""DAW protocol and disclosure. Every packet is generated in memory."""

import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import socket
import tempfile
from unittest.mock import patch

import numpy as np
import pytest
import soundfile as sf

from oida.daw_socket import serve
from oida.integrations import runtime_environment
from test_source_capture import setup  # noqa: F401

TARGET = dict(
    harness="codex", model_id="gpt-6.3-astra", deployment_id="a" * 64, effort="high"
)


@pytest.fixture
def owner(setup):  # noqa: F811
    client = setup()
    return client.app.state.daw_owner


def session(owner, instance="one"):
    base = dict(v=1, instance_id=instance, operation_id=instance)
    catalog = owner.handle(dict(**base, op="discover"))
    assert catalog["ok"] and "identity_url" in catalog
    return dict(**base, session=catalog["session"])


def prepare(base, **changes):
    return {
        **base,
        **dict(
            op="prepare",
            route_preset="signal",
            sample_rate=16000,
            seconds=1,
            consent_granted=True,
            buses=["A"],
            channels={"A": 1},
        ),
        **changes,
    }


def samples(level):
    return base64.b64encode(
        (level * np.sin(np.arange(16000) * 0.1)).astype("<f4")
    ).decode()


def packet(base, grant, **changes):
    return {
        **base,
        **dict(
            op="listen",
            epoch=0,
            start_sample=42,
            ticket=grant["ticket"],
            audio={"A": samples(0.1)},
        ),
        **changes,
    }


def test_real_local_socket_and_dsp(owner):
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        path = Path(directory) / "socket"

        def exchange(body):
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(10)
                client.connect(str(path))
                client.sendall(json.dumps(body).encode() + b"\n")
                return json.loads(client.makefile().readline())

        with serve(owner, path):
            assert path.stat().st_mode & 0o777 == 0o600
            base = dict(v=1, operation_id="test", instance_id="test")
            base["session"] = exchange(dict(**base, op="discover"))["session"]
            grant = exchange(prepare(base, buses=["A", "B"], channels=dict(A=1, B=1)))
            request = packet(base, grant, audio=dict(A=samples(0.1), B=samples(0.05)))
            answer = exchange(request)
            assert answer["ok"] and "6.0 dB" in answer["reading"]
            assert answer["model_id"] == "DSP only"
            assert not exchange(request)["ok"]
            assert not exchange(prepare(base))["ok"]
            assert not owner.ctx.background.state.recent_events
            assert not list(owner.ctx.config.data_dir.glob("daw-*"))
        assert not path.exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"consent_granted": False},
        {"consent_granted": "true"},
        {"channels": {"A": 3}},
        {"seconds": 0},
        {"buses": ["A", "A"]},
        {"sample_rate": 192001},
        {"route_preset": "unsupported"},
        {"audio_model": "agent-invalid"},
        {"group_id": "notvalid"},
        {"listening_mode": "unsupported"},
        {"route_preset": "basic", "audio_model": "instruct"},
    ],
)
def test_invalid_capture_rejected_before_ticket(owner, changes):
    response = owner.handle(prepare(session(owner), **changes))
    assert not response["ok"] and not owner.jobs


@pytest.mark.parametrize(
    "reason",
    ["short", "NaN", "missing", "change", "cancel", "expired", "cross", "ticket"],
)
def test_fail_before_inference(owner, reason):
    base = session(owner)
    grant = owner.handle(prepare(base))
    request = packet(base, grant)
    if reason == "short":
        request["audio"]["A"] = "AAAA"
    elif reason == "NaN":
        request["audio"]["A"] = samples(float("nan"))
    elif reason == "missing":
        request["audio"] = {}
    elif reason == "change":
        owner.ctx.listening_identity_store.save("new revision")
    elif reason == "expired":
        owner.clock = lambda: 10**12
    elif reason == "cross":
        request["session"] = session(owner, "second")["session"]
    elif reason == "cancel":
        assert owner.handle(dict(**base, op="cancel"))["ok"]
    elif reason == "ticket":
        request["ticket"] = "fake"
    with patch.object(owner.ctx, "gateway_listen_endpoint") as call:
        assert not owner.handle(request)["ok"]
        call.assert_not_called()


def test_linked_instances(owner):
    requests = []
    for slot in [3, 1, 2]:
        base = session(owner, str(slot))
        grant = owner.handle(
            prepare(
                base,
                group_id="projectCode",
                group_size=3,
                group_slot=slot,
                start_sample=42,
            )
        )
        assert grant["ok"]
        requests.append(packet(base, grant, audio={"A": samples(0.1 * slot)}))
    assert not owner.handle(
        prepare(
            session(owner, "duplicate"),
            group_id="projectCode",
            group_size=3,
            group_slot=2,
            start_sample=42,
        )
    )["ok"]
    with ThreadPoolExecutor(3) as workers:
        answers = list(workers.map(owner.handle, requests))
    assert all(
        r["ok"] and "Track 3" in r["reading"] and "9.5 dB" in r["reading"]
        for r in answers
    )
    assert len({r["reading"] for r in answers}) == 1
    assert not owner.groups and not owner.jobs


def test_workspace_install_preserves_pins(monkeypatch):
    monkeypatch.setenv("TELAR_WORKSPACE_ID", "fixture")
    monkeypatch.setenv("KHIPU_WORKSPACE_GENERATION", "generation")
    monkeypatch.setenv("KHIPU_WORKSPACE_BINDING", "b" * 64)
    monkeypatch.setenv("OIDA_AUTH_TOKEN", "not-shared")
    env = runtime_environment()
    assert (
        env["KHIPU_WORKSPACE_ID"] == "fixture"
        and env["KHIPU_WORKSPACE_BINDING"] == "b" * 64
    )
    assert "OIDA_AUTH_TOKEN" not in env
    monkeypatch.setenv("KHIPU_WORKSPACE_ID", "different")
    with pytest.raises(ValueError):
        runtime_environment()


def test_external_explicit_and_bound(setup):  # noqa: F811
    client = setup()
    owner = client.app.state.daw_owner
    ctx = owner.ctx
    raw = io.BytesIO()
    sf.write(raw, np.zeros(16000), 16000, format="WAV", subtype="PCM_16")
    body = dict(
        operation_id="external",
        target=TARGET,
        wav_base64=base64.b64encode(raw.getvalue()).decode(),
        consent_granted=True,
        allow_external_audio=True,
        allow_speech=True,
    )
    endpoint = "/agent-listening/listen"
    assert client.get("/agent-listening/status").json()["status"] == "disabled"
    assert (
        client.post(endpoint, json={**body, "operation_id": "disabled"}).status_code
        == 423
    )
    assert not (ctx.config.data_dir / "agent-listening").exists()
    settings = ctx.reasoning_settings.load().model_copy(
        update={"allow_external_audio": True}
    )
    ctx.listening_identity_store.save("Do not share implicitly")
    called = []

    def simulate(request, wav, authorize, cancelled):
        assert authorize(request) and not cancelled()
        assert request.identity is None and not request.memory
        called.append(request)
        return dict(
            status="completed",
            receipt=dict(
                contract="oida/agent-listening/v1",
                operation=request.operation,
                requested=request.target(),
                effective_model=request.model_id,
                effort=request.effort,
                status="completed",
                submitted=True,
                delivery="accepted",
            ),
            report=dict(
                input_refs=["sha256:" + "b" * 64],
                features=[{"claim": {"statement": "Tone."}}],
                limitations=["Uncertain."],
            ),
        )

    with (
        patch.object(ctx.agent_listener, "listen", side_effect=simulate),
        patch.object(
            ctx.agent_listener,
            "status",
            return_value={"models": [dict(**TARGET, qualified=True)]},
        ),
        patch.object(type(ctx.reasoning_settings), "load", return_value=settings),
    ):
        assert (
            client.post(
                endpoint,
                json={**body, "operation_id": "nogrant", "allow_speech": False},
            ).status_code
            == 423
        )
        assert (
            client.post(
                endpoint,
                json={**body, "operation_id": "notext", "focus_question": "Listen"},
            ).status_code
            == 423
        )
        result = client.post(endpoint, json=body)
        assert result.status_code == 200 and result.json()["status"] == "completed", (
            result.text
        )
        assert client.post(endpoint, json=body).status_code == 409
        with patch.object(
            ctx.agent_listener,
            "listen",
            return_value=dict(
                status="completed", receipt={"submitted": True}, report="unverified"
            ),
        ):
            unconfirmed = client.post(
                endpoint, json={**body, "operation_id": "unconfirmed"}
            )
            assert unconfirmed.status_code == 502
            assert "unverified" not in unconfirmed.text
        base = session(owner)
        fields = dict(route_preset="basic", audio_model="agent-" + "a" * 64 + "-high")
        assert not owner.handle(prepare(base, **fields))["ok"]
        base["operation_id"] = "different"
        grant = owner.handle(
            prepare(base, **fields, allow_speech=True, allow_external_audio=True)
        )
        assert grant["ok"], grant
        reply = owner.handle(packet(base, grant))
        assert reply["ok"] and "Tone." in reply["reading"], reply
    assert len(called) == 2
    assert not owner.ctx.background.state.recent_events


def test_discovery_does_not_wait_for_a_model_load():
    import threading
    from oida.engine_mps import MpsMossEngine

    engine = object.__new__(MpsMossEngine)
    engine._cache_lock = threading.RLock()
    engine._models = engine._processors = {"local": object()}
    with ThreadPoolExecutor(1) as pool:
        with engine._cache_lock:
            assert pool.submit(engine.peek_resident, "local").result(timeout=2) is None
        assert engine.peek_resident("local")
        assert not engine.peek_resident("other")


@pytest.mark.parametrize("match", [True, False])
def test_warm_requires_exact_deployment(owner, match):
    from oida.reasoning.model_catalog import find_model_spec
    from oida.reasoning.audio_selection import selector

    base = session(owner)
    spec = find_model_spec("oida_moss", "MOSS-Audio-4B-Instruct")
    model = selector(spec)
    receipt = dict(
        status="ready",
        model_id=spec.id,
        deployment_id=model.deployment_id if match else "another",
    )
    with (
        patch.object(owner, "_models", return_value={spec.id: spec}),
        patch.object(owner.ctx, "warm_selection", return_value=receipt) as loader,
    ):
        request = dict(**base, op="warm", audio_model=spec.id)
        answer = owner.handle(request)
        assert answer["ok"] is match
        assert not owner.handle(request)["ok"]
        loader.assert_called_once()
        assert loader.call_args.args[0].audio_model == model
        assert not owner.jobs


@pytest.mark.parametrize("status", ["accepted", "failed", None])
def test_daw_discloses_pass_failure_and_measured_silence(owner, status):
    from oida.reasoning.model_catalog import find_model_spec
    from oida.reasoning.audio_selection import selector

    base = session(owner)
    spec = find_model_spec("oida_moss", "MOSS-Audio-4B-Instruct")
    grant = owner.handle(prepare(base, buses=["A", "B"], channels=dict(A=1, B=1)))
    # Isolate the projection from local checkpoint availability.
    owner.jobs[base["operation_id"]].model = selector(spec)
    event = dict(
        listening_identity=owner.ctx.listening_identity_store.snapshot().event_block(),
        pass_provenance=[dict(actual_audio_model=selector(spec).model_dump())],
        listening_plan=dict(
            pass_status={"caption": status} if status else {},
            mode_status={"test-mode": "executed"},
        ),
        reading="Pulses.",
    )
    response = dict(outcome="listened", retention_allowed=False, listening_event=event)
    with patch.object(owner.ctx, "gateway_listen_endpoint", return_value=response):
        reply = owner.handle(
            packet(base, grant, audio={"A": samples(0.1), "B": samples(0)})
        )
    assert reply["ok"], reply
    assert reply["outcome"] == ("listened" if status == "accepted" else "partial")
    assert reply["reading"].count("Pulses.") == 1
    assert "B · Digital silence" in reply["reading"]
    assert "test-mode executed" in reply["evidence"]
    assert ("caption " + status if status else "pass status unknown") in reply[
        "evidence"
    ]


def test_abandoned_question_is_released_without_more_requests(owner):
    owner.clock = lambda: 10
    base = session(owner)
    assert owner.handle(prepare(base, focus_question="Temporary question"))["ok"]
    owner.clock = lambda: 131
    owner.expire()
    assert not owner.jobs
    assert owner.sessions and owner.seen
    owner.close()
    assert not owner.sessions and not owner.seen


def test_socket_recovers_only_a_confirmed_abandoned_owner(owner):
    import subprocess
    import sys

    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        path = Path(directory) / "daw.sock"
        # Simulate loss of the daemon before it can clean up the socket.
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from oida.daw_socket import _endpoint; import os,sys; from pathlib import Path\n"
                "with _endpoint(Path(sys.argv[1])): os._exit(0)",
                str(path),
            ],
            check=True,
            timeout=25,
        )
        assert path.is_socket()
        with serve(owner, path):
            with pytest.raises(BlockingIOError), serve(owner, path):
                pytest.fail("duplicate listener")
            assert path.is_socket()
        assert not path.exists()
        with socket.socket(socket.AF_UNIX) as unrelated:
            unrelated.bind(str(path))
        with pytest.raises(FileExistsError), serve(owner, path):
            pytest.fail("unrelated socket")
        assert path.is_socket()
        path.unlink()
        path.write_text("other file")
        with pytest.raises(ValueError), serve(owner, path):
            pytest.fail("regular file")
        assert path.read_text() == "other file"
