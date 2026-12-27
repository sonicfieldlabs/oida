"""Synthetic input only. The stub and fake transport must see no denied input."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import soundfile as sf

from oida.engine_sglang import SGLangMossEngine
from oida.recipes import get_recipe
from test_runtime_attribution import client as client
from test_source_capture import setup as setup
from test_source_admission import request


NATIVE = "/native/system-audio/analyze"
DIRECT = {
    "/events": {},
    "/caption": {},
    "/transcribe": {},
    "/speech": {},
    "/music": {},
    "/moss-analysis": {},
    "/qa": {"question": "How long?"},
    "/think": {"instruction": "Describe duration."},
}
STRUCTURED = {"/report": {}, "/akouo/listen": {}, NATIVE: {"duration_s": 0.5}}


def activate(client, *rules):
    text = "# Room\ncovenant: room/1\n## rules\n" + "".join(
        f"- {rule}\n" for rule in rules
    )
    response = client.put(
        "/covenant", json={"name": "room", "text": text, "activate": True}
    )
    assert response.status_code == 200, response.text


def forbidden(*args, **kwargs):
    pytest.fail("denied input reached a model, writer or content publisher")


@pytest.mark.parametrize(
    "rule",
    [
        "do not listen: file, system output",
        "require consent",
        "max window: 1 s",
        "quiet hours: 00:00-23:59",
        "require speech-free audio",
    ],
)
def test_denied_before_dispatch(client, tmp_path, monkeypatch, rule):
    activate(client, rule)
    # A quiet-hours fixture with a deterministic time, including at midnight.
    if rule.startswith("quiet hours"):
        monkeypatch.setattr(
            "oida.covenant.CovenantEngine.refuse_quiet_hours", lambda self: rule
        )
    path = tmp_path / "one-frame-over.wav"
    sf.write(path, np.zeros(96001), 96000)
    for target in (
        "oida.audio_decisions.for_listening",
        "oida.server.report",
        "oida.reasoning.audio_router.RoutedAudioEngine.generate",
        "oida.memory.AkousmataStore.remember",
    ):
        monkeypatch.setattr(target, forbidden)
    for route, options in {**DIRECT, **STRUCTURED}.items():
        response = client.post(route, json={"path": str(path), **options})
        assert response.status_code == 423, (route, response.text)


def test_source_bound_precedes_auto(client, tmp_path, monkeypatch):
    req = request(tmp_path)
    sf.write(req["path"], np.zeros(96001), 96000)
    monkeypatch.setattr("oida.audio_decisions.for_listening", forbidden)
    response = client.post("/gateway/listen", json={**req, "route_preset": "auto"})
    assert response.status_code == 400, response.text


def test_direct_file_replaced_during_window_check(client, tmp_path, monkeypatch):
    from oida.routes import perception_policy

    activate(client, "max window: 1 s")
    path = request(tmp_path)["path"]
    measure = perception_policy.measured_seconds

    def replace_after_measurement(source):
        seconds = measure(source)
        sf.write(path, np.zeros(96001), 96000)
        return seconds

    monkeypatch.setattr(
        perception_policy, "measured_seconds", replace_after_measurement
    )
    monkeypatch.setattr("oida.server.report", forbidden)
    response = client.post("/report", json={"path": path})
    assert response.status_code == 409, response.text


@pytest.mark.parametrize(
    "url",
    ["https://worker.example", "https://192.168.1.2", "https://localhost.example"],
)
def test_remote_sglang_never_gets_path_or_instructions(url, tmp_path):
    transport = Mock()
    with pytest.raises(ValueError, match="loopback"):
        SGLangMossEngine(SimpleNamespace(sglang_base_url=url), transport=transport)
    engine = SGLangMossEngine(
        SimpleNamespace(sglang_base_url="http://[::1]:9000"), transport=transport
    )
    engine.base_url = url
    path = tmp_path / "private.wav"
    path.touch()
    with pytest.raises(ValueError, match="loopback"):
        engine.generate(
            str(path), "private orientation", get_recipe("caption_dense").settings
        )
    transport.request.assert_not_called()


def test_legacy_filters_passes_and_redacts_structured_results(
    client, tmp_path, monkeypatch
):
    from oida import server

    activate(client, "ignore: speech, music", "do not reveal: events, spectral detail")
    path = request(tmp_path)["path"]
    report = Mock(wraps=server.report)
    monkeypatch.setattr(server, "report", report)
    for endpoint in ("/report", "/akouo/listen"):
        response = client.post(endpoint, json={"path": path})
        assert response.status_code == 200, response.text
        assert report.call_args.kwargs["passes"] == ["caption"]
        body = response.json()
        payload = body.get("perception_report", body)
        assert not payload["events"]
        assert not payload["speech"].get("present")
        assert not payload["music"].get("present")
        assert "rmsDbfs" not in payload["dsp"]["features"]
    monkeypatch.setattr(
        "oida.reasoning.audio_router.RoutedAudioEngine.generate", forbidden
    )
    for endpoint, opts in DIRECT.items():
        response = client.post(endpoint, json={"path": path, **opts})
        assert response.status_code == 423, (endpoint, response.text)


def test_native_mode_auto_consent_identity_and_operation(client, tmp_path, monkeypatch):
    activate(client, "require consent", "max window: 1 s")
    route = {"kind": "noise", "preset": "signal", "applied": True}
    auto = Mock(return_value=route)
    monkeypatch.setattr("oida.audio_decisions.for_listening", auto)
    monkeypatch.setattr(
        "oida.reasoning.audio_router.RoutedAudioEngine.generate", forbidden
    )
    path = request(tmp_path)["path"]
    req = {
        "path": path,
        "duration_s": 1,
        "route_preset": "auto",
        "capture_direction": "past",
        "focus_question": "Describe dynamics",
        "listening_mode": "signal-inspection-listening",
        "consent_granted": True,
        "remember": True,
        "operation_id": "owned-sound",
    }
    assert (
        client.post(NATIVE, json={**req, "consent_granted": "true"}).status_code == 422
    )
    response = client.post(NATIVE, json=req)
    assert response.status_code == 200, response.text
    body = response.json()
    event = body["listening_event"]
    assert event["source"]["type"] == "system_output"
    assert event["source"]["details"]["source_route"] == body["source_route"]
    assert event["capture"]["direction"] == "past"
    assert (
        event["segment"]["metadata"]["source_adapter"]
        == "macos-screencapturekit-system-audio"
    )
    assert event["audio_route"]["preset"] == "signal"
    assert event["memory"]["saved_trace_id"] == body["trace"]["id"]
    assert body["background"]["state"]["latest_event"]["id"] == event["id"]
    assert client.get("/operations/owned-sound").json()["event_id"] == event["id"]
    assert client.post(NATIVE, json=req).status_code == 409
    auto.assert_called_once()


@pytest.mark.parametrize("privacy", ["incognito", "global", "covenant"])
def test_native_withheld_memory_has_no_history_or_publication(
    client, tmp_path, monkeypatch, privacy
):
    req = {
        "path": request(tmp_path)["path"],
        "route_preset": "signal",
        "remember": True,
    }
    if privacy == "incognito":
        req["privacy_mode"] = "incognito"
    elif privacy == "global":
        client.post(
            "/background/config", json={"updates": {"incognito": True}}
        ).raise_for_status()
    else:
        activate(client, "do not retain: memory, raw audio")
    monkeypatch.setattr("oida.memory.AkousmataStore.remember", forbidden)
    monkeypatch.setattr("oida.routes.helpers.EventBroadcaster.publish", forbidden)
    response = client.post(NATIVE, json=req)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["trace"] is None
    assert body["discard_capture"]
    assert not body["background"]["state"]["recent_events"]
    assert body["background"]["state"]["latest_event"] is None
    assert not (tmp_path / "runtime" / "recent-results.json").exists()
    # Caller-owned originals stay untouched, even when the client should release a capture.
    assert Path(req["path"]).is_file()


@pytest.mark.parametrize("endpoint", [NATIVE, "/akouo/listen", "/report", "/caption"])
def test_policy_changed_before_publication(client, tmp_path, monkeypatch, endpoint):
    from oida import server
    from oida.routes import gateway_basic

    def revoke(*args, **kwargs):
        result = original(*args, **kwargs)
        activate(client, "do not listen: file, system output")
        return result

    if endpoint == "/caption":
        original = gateway_basic.caption
        monkeypatch.setattr(gateway_basic, "caption", revoke)
    else:
        original = server.report
        monkeypatch.setattr(server, "report", revoke)
    monkeypatch.setattr("oida.memory.AkousmataStore.remember", forbidden)
    response = client.post(
        endpoint, json={"path": request(tmp_path)["path"], "remember": True}
    )
    assert response.status_code == 423, response.text
    assert client.get("/background/status").json()["state"]["latest_event"] is None


def test_pending_capture_forwards_controls_only_to_claimant(client):
    activate(client, "require consent")
    controls = {
        "consent_granted": True,
        "focus_question": "A private instruction",
        "listening_mode": "signal-inspection-listening",
        "model_id": "instruct",
    }
    endpoint = "/background/capture-request"
    assert client.post(endpoint, json={}).status_code == 423
    response = client.post(endpoint, json={"source": "mic", **controls})
    assert response.status_code == 200, response.text
    assert controls["focus_question"] not in client.get("/background/status").text
    identifier = response.json()["capture_request"]["id"]
    claim = client.post(endpoint + "/claim", json={"id": identifier}).json()[
        "capture_request"
    ]
    assert all(claim[key] == value for key, value in controls.items())
    assert not client.post(endpoint + "/claim", json={"id": identifier}).json()[
        "claimed"
    ]


def test_upload_and_live_use_measured_bound_and_real_source(
    client, tmp_path, monkeypatch
):
    path = Path(request(tmp_path)["path"])
    session_id = client.post(
        "/live/start", json={"source_type": "system_output"}
    ).json()["session_id"]
    activate(client, "require consent", "max window: 1 s")
    sf.write(path, np.zeros(96001), 96000)
    for endpoint in ("/upload", "/remote/listen", "/live/ingest"):
        for consent in ("true", "false"):
            response = client.post(
                endpoint,
                data={"session_id": session_id, "consent_granted": consent},
                files={"file": ("source.wav", path.read_bytes(), "audio/wav")},
            )
            assert response.status_code == 423, (endpoint, response.text)
    assert not list((tmp_path / "audio").glob("*.wav"))
    sf.write(path, np.zeros(96000), 96000)
    response = client.post(
        "/live/ingest",
        data={"session_id": session_id, "consent_granted": "true"},
        files={"file": ("source.wav", path.read_bytes(), "audio/wav")},
    )
    assert response.status_code == 200, response.text
    opts = {
        "session_id": session_id,
        "seconds": 1,
        "analyze": True,
        "route_preset": "signal",
    }
    for endpoint in ("/live/capture", "/background/capture"):
        assert client.post(endpoint, json=opts).status_code == 423
        allowed = client.post(endpoint, json={**opts, "consent_granted": True})
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["listening_event"]["source"]["type"] == "system_output"
    activate(client, "do not listen: system output")
    monkeypatch.setattr("oida.live.write_capture", forbidden)
    for endpoint in ("/live/capture", "/background/capture"):
        assert (
            client.post(endpoint, json={**opts, "consent_granted": True}).status_code
            == 423
        )


@pytest.mark.parametrize("mutation", ["source", "covenant"])
def test_auto_cannot_change_the_admitted_input_or_policy(
    client, tmp_path, monkeypatch, mutation
):
    path = request(tmp_path)["path"]
    activate(client, "max window: 1 s")

    def decide(*args, **kwargs):
        if mutation == "source":
            sf.write(path, np.zeros(96001), 96000)
        else:
            activate(client, "do not listen: system output")
        return {"kind": "noise", "preset": "basic", "applied": True}

    monkeypatch.setattr("oida.audio_decisions.for_listening", decide)
    monkeypatch.setattr("oida.server.report", forbidden)
    monkeypatch.setattr("oida.memory.AkousmataStore.remember", forbidden)
    response = client.post(
        NATIVE, json={"path": path, "route_preset": "auto", "remember": True}
    )
    assert response.status_code == (409 if mutation == "source" else 423), response.text


def test_rerun_and_generation_need_new_consent(client, tmp_path, monkeypatch):
    path = request(tmp_path)["path"]
    event = client.post(
        "/listen-event", json={"path": path, "route_preset": "signal"}
    ).json()["listening_event"]
    generation = client.post("/generation/prompt", json={"event": event}).json()
    activate(client, "require consent")
    for endpoint, extra in (
        ("/listen-event/rerun", {"event": event}),
        ("/generation/relisten", {"generation_id": generation["id"]}),
    ):
        req = {"path": path, "route_preset": "signal", **extra}
        with monkeypatch.context() as patch:
            patch.setattr("oida.server.report", forbidden)
            patch.setattr("oida.routes.helpers.audio_segment_from_path", forbidden)
            assert client.post(endpoint, json=req).status_code == 423
        response = client.post(endpoint, json={**req, "consent_granted": True})
        assert response.status_code == 200, response.text


def test_all_direct_routes_accept_an_explicit_grant(client, tmp_path):
    path = request(tmp_path)["path"]
    activate(client, "require consent", "max window: 1 s")
    for endpoint, options in {**DIRECT, **STRUCTURED}.items():
        response = client.post(
            endpoint, json={"path": path, "consent_granted": True, **options}
        )
        assert response.status_code == 200, (endpoint, response.text)


def test_private_song_lookup_and_denied_music_never_send(client, tmp_path, monkeypatch):
    monkeypatch.setattr("oida.server.identify_song", forbidden)
    req = {"path": request(tmp_path)["path"], "route_preset": "music", "song_id": True}
    response = client.post(NATIVE, json={**req, "privacy_mode": "incognito"})
    assert response.status_code == 200, response.text
    assert response.json()["listening_event"]["music_id"]["provider"] == "withheld"
    for rule in ("do not reveal: song identity", "ignore: music"):
        activate(client, rule)
        response = client.post(NATIVE, json=req)
        assert response.status_code == 200, response.text
        assert response.json()["listening_event"]["music_id"]["provider"] == "withheld"


def test_loopback_sglang_refuses_unobservable_preprocessing(tmp_path):
    from oida.input_binding import InputBindingChanged, enforce_input_bindings

    transport = Mock()
    engine = SGLangMossEngine(
        SimpleNamespace(sglang_base_url="http://127.0.0.1"), transport=transport
    )
    path = request(tmp_path)["path"]
    assert engine.prepare_input_binding(path)["status"] == "unknown"
    with enforce_input_bindings({"instruct": "binding:sha256:fixture"}):
        with pytest.raises(InputBindingChanged):
            engine.generate(
                path, "private orientation", get_recipe("caption_dense").settings
            )
    transport.request.assert_not_called()


def test_live_frame_rounding_and_manifest_are_checked_at_write(client, tmp_path):
    path = Path(request(tmp_path)["path"])
    session_id = client.post("/live/start", json={}).json()["session_id"]
    response = client.post(
        "/live/ingest",
        data={"session_id": session_id},
        files={"file": ("ring.wav", path.read_bytes(), "audio/wav")},
    )
    assert response.status_code == 200, response.text
    # 48003.84 frames would round up to 48004, over the authorized duration.
    activate(client, "max window: 0.50004 s", "do not retain: memory")
    for route in ("/live/capture", "/background/capture"):
        response = client.post(
            route, json={"session_id": session_id, "seconds": 0.50004}
        )
        assert response.status_code == 423, (route, response.text)
    assert not list((tmp_path / "audio").glob("*-oida-capture-last-*.wav"))
    client.post("/live/stop", json={"session_id": session_id}).raise_for_status()
    assert not list((tmp_path / "runtime").rglob("live-*.json"))


def test_hardware_capture_checks_before_open_and_releases_on_revocation(
    client, monkeypatch
):
    from oida import device_inputs

    opened = []

    def fake_start(self, device_id, label, source_type, recheck):
        recheck()
        session = self.live.start(source_type=source_type, source_label=label)
        self.current = {
            "id": "synthetic",
            "session_id": session["session_id"],
            "device": label,
            "source_type": source_type,
            "folder": Mock(),
            "process": Mock(),
            "chunks": [],
            "error": None,
            "recheck": recheck,
        }
        self.current["process"].poll.return_value = None
        opened.append(self.current)
        return self.status("synthetic")

    monkeypatch.setattr(device_inputs.MacInputs, "start", fake_start)
    monkeypatch.setattr(device_inputs, "system_output_backend", forbidden)
    mic = {"device_id": "1", "device_label": "Synthetic"}
    activate(client, "require consent")
    assert client.post("/inputs/start", json=mic).status_code == 423
    assert client.post("/inputs/system-output/start").status_code == 423
    assert (
        client.post("/inputs/start", json={**mic, "consent_granted": "yes"}).status_code
        == 422
    )
    activate(client, "max window: 1 s")
    assert client.post("/inputs/start", json=mic).status_code == 423
    assert not opened
    activate(client, "require consent")
    response = client.post("/inputs/start", json={**mic, "consent_granted": True})
    assert response.status_code == 200, response.text
    activate(client, "do not listen: microphone")
    assert client.post("/inputs/synthetic/status").status_code == 423
    opened[0]["process"].terminate.assert_called_once()
    opened[0]["folder"].cleanup.assert_called_once()
    assert client.post("/inputs/synthetic/status").status_code == 409


def test_window_and_native_dsp_require_a_separate_explicit_grant(
    client, tmp_path, monkeypatch
):
    from test_agent_native import body

    request_data = body(tmp_path, "none")
    path = request_data["path"]
    activate(client, "require consent")
    with monkeypatch.context() as patch:
        patch.setattr("oida.audio_window.audio_window", forbidden)
        patch.setattr("oida.agent_native.native_measure", forbidden)
        for endpoint, req in (
            ("/gateway/listen-window", {"path": path, "seconds": 0.1}),
            (
                "/gateway/listen",
                {
                    "path": path,
                    "route_preset": "signal",
                    "aperture": {"mode": "centaur"},
                },
            ),
            ("/sources/agent-native", request_data),
            (
                "/gateway/listen",
                {
                    "path": path,
                    "route_preset": "agent-native",
                    "native_options": {
                        **request_data,
                        "operation_id": "missing-top-grant",
                    },
                },
            ),
        ):
            response = client.post(endpoint, json=req)
            assert response.status_code == 423, (endpoint, response.text)
    response = client.post(
        "/gateway/listen",
        json={
            "path": path,
            "route_preset": "agent-native",
            "consent_granted": True,
            "native_options": {**request_data, "operation_id": "authorized"},
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["outcome"] == "measured"
    activate(client, "do not reveal: spectral detail")
    monkeypatch.setattr("oida.agent_native.native_measure", forbidden)
    response = client.post(
        "/sources/agent-native",
        json={
            **request_data,
            "operation_id": "spectral",
            "consent_granted": True,
        },
    )
    assert response.status_code == 423, response.text


def test_native_dsp_rechecks_bound_bytes_and_policy_at_commit(
    client, tmp_path, monkeypatch
):
    from oida import agent_native
    from test_agent_native import body

    request_data = body(tmp_path, "record")
    original = agent_native.native_measure

    def revoke(*args, **kwargs):
        result = original(*args, **kwargs)
        activate(client, "do not retain: memory")
        return result

    monkeypatch.setattr(agent_native, "native_measure", revoke)
    response = client.post("/sources/agent-native", json=request_data)
    assert response.status_code == 423, response.text
    from akousma import AkousmataStore

    with AkousmataStore(tmp_path / "store") as store:
        assert store.query(limit=1) == []


def test_source_capture_consent_precedes_worker_and_reaches_gateway(setup, monkeypatch):
    from test_source_capture import source

    owner = setup([source()])
    activate(owner, "require consent")
    captured = []

    def capture(_source, seconds, path, cancel):
        captured.append(seconds)
        sf.write(path, np.zeros(round(96000 * seconds)), 96000)

    monkeypatch.setattr("oida.source_api.capture_audio", capture)
    endpoint = "/sources/capture/fixture/listen"
    req = {"acquisition_id": "local", "seconds": 0.25, "route_preset": "signal"}
    assert owner.post(endpoint, json=req).status_code == 423
    assert not captured
    response = owner.post(endpoint, json={**req, "consent_granted": True})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["outcome"] == "listened"
    assert captured == [0.25]


@pytest.mark.parametrize(
    "rule",
    ["do not reveal: spectral detail", "require speech-free audio", "require consent"],
)
def test_spectrum_obeys_policy_before_measurement(client, tmp_path, monkeypatch, rule):
    from test_digital_sectors import request as spectrum

    activate(client, rule)
    monkeypatch.setattr("oida.digital_sectors.measure", forbidden)
    response = client.post("/sources/spectrum", json=spectrum(tmp_path))
    assert response.status_code == 423, response.text
