"""Offline contract tests. No audio provider, real project or runtime required."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest
from akouo_contract import CONTRACT
from akouo_contract.router import route
from fastapi.testclient import TestClient

from harness.akouo.command import build_apparatus, build_harness_output
from harness.akouo.loader import AkouoLoader
from harness.akouo.routing import (
    available_harness_controls,
    claim_permissions_for,
    routing_plan,
)
from oida.akouo_skills import PRESETS, akouo_manifest
from oida.engine_base import EngineResult, EngineUnavailable
from oida.engine_stub import StubMossEngine
from oida.pass_provenance import pass_receipt
from oida.reasoning.audio_selection import selector
from oida.reasoning.model_catalog import find_model_spec
from oida.reasoning.prompts import trusted_route_instructions
from oida.server import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    from oida import server

    for key in list(os.environ):
        if key.startswith(("OIDA_", "AEAR_", "HMM_")):
            monkeypatch.delenv(key)
    for name in ["OIDA_DATA_DIR", "OIDA_AUDIO_DIR", "AKOUSMATA_PATH"]:
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("AKOUSMATA_WATCHER", "0")
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path / "resources"))
    monkeypatch.setenv("OIDA_MOSS_AUDIO_REPO", str(tmp_path / "no-scanned-models"))
    monkeypatch.setenv("OIDA_MOSS_PREWARM", "0")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setattr(server, "scan_moss_models", lambda root, configured=(): [])
    model_paths = {}
    for kind in ("Instruct", "Thinking"):
        path = tmp_path / ("MOSS-Audio-4B-" + kind)
        path.mkdir()
        (path / "config.json").write_text("{}")
        monkeypatch.setenv(f"OIDA_MOSS_{kind.upper()}_MODEL", str(path))
        model_paths[kind] = str(path)

    class FakeLocal(StubMossEngine):
        profile = "fake-local"
        calls = []
        config = SimpleNamespace(resident_mode="single")

        def set_model(self, model_kind, model_id):
            pass

        def generate(self, audio_path, prompt, settings, thinking_budget=None):
            self.calls.append((settings.model_kind, prompt))
            kind = (
                "Thinking"
                if settings.model_kind in {"music", "thinking"}
                else "Instruct"
            )
            model = model_paths[kind]
            return EngineResult(
                text="A steady tone fades away.",
                model=model,
                profile=self.profile,
                settings=settings,
                pass_provenance=[
                    pass_receipt(
                        model=model,
                        provider="local-moss",
                        model_kind=settings.model_kind,
                    )
                ],
            )

    local = FakeLocal()
    monkeypatch.setattr(server, "build_engine", lambda config: local)
    return TestClient(create_app(profile="mac-mps"), base_url="http://127.0.0.1"), local


def select(kind):
    return selector(find_model_spec("oida_moss", "MOSS-Audio-4B-" + kind)).model_dump()


def test_router_defaults_and_owner_contract(client):
    api, _ = client
    for body in [{}, {"evidence_level": "audio_available"}]:
        result = api.post("/gateway/route", json=body)
        assert result.status_code == 200, result.text
        plan = result.json()["routing_plan"]
        assert plan["evidence_level"] == "none"
        assert not plan["claim_permissions"]["measured_allowed"]
        AkouoLoader().validate("routing-plan", plan)
    assert api.post(
        "/gateway/route", json={"evidence_level": "invented"}
    ).status_code in {400, 422}
    with pytest.raises(ValueError):
        claim_permissions_for("invented")
    assert akouo_manifest()["owner_contract"] == CONTRACT
    assert available_harness_controls()["owner_contract"] == CONTRACT
    expected = route(
        prompt="a melody with piano",
        input_type="audio_file",
        command="/listen",
        audio_inspection=True,
    )
    plan = routing_plan(
        "input",
        command="/listen",
        evidence_level="measured_signal",
        prompt="a melody with piano",
    )
    assert [x["mode"] for x in plan["mode_chain"]] == [
        expected[key] for key in ("primary", "secondary", "corrective")
    ]
    comparative = routing_plan("input", command="/one-sound-many-ears")
    assert len(comparative["mode_chain"]) == 15


@pytest.mark.parametrize("preset", PRESETS, ids=lambda preset: preset.id)
def test_canonical_command_validation(preset):
    output = build_harness_output(
        {"dsp": {"sampleRate": 96000, "channelCount": 2}}, command=preset.akouo_command
    )
    AkouoLoader().validate("command-output", output)
    assert [mode["mode"] for mode in output["routing_plan"]["mode_chain"]] == [
        item["listening_mode"] for item in output["outputs"]
    ]


@pytest.mark.parametrize(
    ("preset", "kind", "roles"),
    [
        ("basic", "Instruct", {"caption": "fast_perception"}),
        ("signal", "Instruct", {}),
        (
            "voice",
            "Instruct",
            {"transcribe": "transcription", "speech": "fast_perception"},
        ),
        ("music", "Thinking", {"music": "music_analysis", "caption": "music_analysis"}),
    ],
)
def test_effective_roles_before_dispatch(client, preset, kind, roles):
    api, local = client
    path = api.get("/sample-tone").json()["path"]
    response = api.post(
        "/gateway/listen",
        json={
            "path": path,
            "route_preset": preset,
            "audio_model": select(kind),
            "response_mode": "full",
        },
    )
    assert response.status_code == 200, response.text
    event = response.json()["listening_event"]
    schema = (
        Path(__file__).resolve().parents[1] / "oida/schemas/listening-event.schema.json"
    )
    jsonschema.Draft202012Validator(
        json.loads(schema.read_text()), registry=AkouoLoader().schema_registry()
    ).validate(event)
    assert event["listening_plan"]["pass_roles"] == roles
    assert len(local.calls) == len(roles)
    for card in event["routes"]:
        assert (
            event["listening_plan"]["skill_status"][card["route_id"]]
            == card["structured"]["mode_status"]
        )
    if preset == "music":
        assert (
            event["routes"][0]["structured"]["akouo_output"]["listening_mode"]
            == "musical-aesthetic-listening"
        )


def test_auto_checks_the_decided_route_before_dispatch(client, monkeypatch):
    from oida import audio_decisions

    api, local = client
    path = api.get("/sample-tone").json()["path"]
    monkeypatch.setattr(
        audio_decisions,
        "for_listening",
        lambda *args, **kwargs: {"preset": "music", "applied": True},
    )
    response = api.post(
        "/gateway/listen",
        json={"path": path, "route_preset": "auto", "audio_model": select("Instruct")},
    )
    assert response.status_code == 400, response.text
    assert not local.calls
    response = api.post(
        "/gateway/listen",
        json={"path": path, "route_preset": "auto", "audio_model": select("Thinking")},
    )
    assert response.status_code == 200, response.text


def test_explicit_mode_reaches_model_and_dialogue_without_relabelling_other_skills(
    client,
):
    api, local = client
    mode = "ecological-posthuman-listening"
    path = api.get("/sample-tone").json()["path"]
    response = api.post(
        "/gateway/listen",
        json={
            "path": path,
            "route_preset": "basic",
            "listening_mode": mode,
            "response_mode": "full",
        },
    )
    assert response.status_code == 200, response.text
    assert mode in local.calls[0][1]
    event = response.json()["listening_event"]
    assert event["listening_plan"]["modes"] == [mode]
    assert json.loads(trusted_route_instructions(event))["listening_modes"] == [mode]
    assert all(
        mode not in card["summary"]
        for card in event["routes"]
        if not card["structured"]["akouo_output"]
    )
    signal = next(r for r in event["routes"] if r["route_id"] == "signal-health")
    assert not signal["structured"]["akouo_output"]
    assert signal["structured"]["mode_status"] == "omitted"
    assert event["listening_plan"]["skill_status"]["signal-health"] == "omitted"
    assert json.loads(trusted_route_instructions(event))["mode_status"] == {
        mode: "executed"
    }


def test_incompatible_modes_or_skills_fail_before_dispatch(client):
    api, local = client
    path = api.get("/sample-tone").json()["path"]
    for choice in [
        {"enabled_skill_ids": ["made-up"]},
        {"listening_mode": "agent-native-listening"},
    ]:
        response = api.post("/gateway/listen", json={"path": path, **choice})
        assert response.status_code == 400, response.text
    assert not local.calls


def test_partial_specialist_does_not_claim_failed_identity(client, monkeypatch):
    api, local = client
    path = api.get("/sample-tone").json()["path"]
    api.put("/listening", json={"text": "Attend to texture."})

    def failed(*args, **kwargs):
        raise EngineUnavailable("synthetic failure")

    monkeypatch.setattr(local, "generate", failed)
    response = api.post(
        "/gateway/listen",
        json={
            "path": path,
            "response_mode": "full",
            "specialist_tasks": ["tag_events"],
        },
    )
    assert response.status_code == 200, response.text
    event = response.json()["listening_event"]
    assert event["listening_identity"]["applied_to"] == []
    assert event["listening_plan"]["pass_status"]["caption"] == "failed"


def test_apparatus_uses_observed_input_only():
    dsp = {"sampleRate": 96000, "channelCount": 2, "features": {"a": 0}}
    own = build_apparatus({"dsp": dsp, "engine": {"model": "dsp-only"}})
    assert own["substrate"] == "dsp_toolchain"
    assert (own["sample_rate_hz"], own["channels"]) == (96000, 2)
    assert "MOSS" not in str(own)
    model = {
        "model": "local-one",
        "provider": "local-moss",
        "effective_input": {"status": "known", "sample_rate_hz": 16000, "channels": 1},
    }
    other = {
        "model": "remote-two",
        "provider": "api",
        "effective_input": {"status": "unknown"},
    }
    hybrid = build_apparatus(
        {"dsp": dsp, "engine": {"pass_provenance": [model, other]}}
    )
    assert hybrid["model_ids"] == ["local-one", "remote-two"]
    assert hybrid["sample_rate_hz"] is None and hybrid["channels"] is None
    assert "96000" in str(hybrid["capture_notes"])


def test_every_selectable_mode_reaches_actual_dispatch(client):
    api, local = client
    path = api.get("/sample-tone").json()["path"]
    options = api.get("/listening/options").json()
    assert options["controls"]["owner_contract"] == CONTRACT
    assert set(options["controls"]["selectable_modes"]) == set(
        options["controls"]["modes"]
    ) - {"agent-native-listening"}
    for mode in options["controls"]["selectable_modes"]:
        response = api.post(
            "/gateway/listen",
            json={
                "path": path,
                "listening_mode": mode,
                "response_mode": "full",
            },
        )
        assert response.status_code == 200, response.text
        event = response.json()["listening_event"]
        assert event["listening_plan"]["mode_status"] == {mode: "executed"}
        assert event["listening_plan"]["pass_delivery"] == {"caption": "sent"}
        assert mode in local.calls[-1][1]
        for card in event["routes"]:
            mapped = card["structured"].get("akouo_output")
            if mapped:
                assert mapped["listening_mode"] == mode


def test_legacy_akouo_mode_applied_before_inference(client):
    api, local = client
    path = api.get("/sample-tone").json()["path"]
    for invalid in [
        {"mode": "unknown"},
        {"command": "invented"},
        {"mode": "agent-native-listening"},
    ]:
        denied = api.post("/akouo/listen", json={"path": path, **invalid})
        assert denied.status_code == 400, denied.text
    assert not local.calls
    mode = "material-event-listening"
    result = api.post(
        "/akouo/listen", json={"path": path, "mode": mode, "validate": True}
    )
    assert result.status_code == 200, result.text
    assert result.json()["selected_output"]["listening_mode"] == mode
    for kind, prompt in local.calls:
        assert (mode in prompt) == (kind != "transcription")


def test_explicit_pass_and_covenant_overrides(client):
    api, local = client
    path = api.get("/sample-tone").json()["path"]
    mode = "ecological-posthuman-listening"
    assert (
        api.put("/listening", json={"text": "Attend to small resonances."}).status_code
        == 200
    )
    payload = {
        "path": path,
        "route_preset": "deep",
        "listening_mode": mode,
        "passes": ["transcribe"],
        "focus_question": "What echoes?",
        "audio_model": select("Instruct"),
        "response_mode": "full",
    }
    result = api.post("/gateway/listen", json=payload)
    assert result.status_code == 200, result.text
    event = result.json()["listening_event"]
    assert event["listening_plan"]["pass_roles"] == {"transcribe": "transcription"}
    assert event["listening_plan"]["mode_status"] == {mode: "post_interpretation"}
    assert event["listening_identity"]["applied_to"] == []
    assert all(x not in local.calls[0][1] for x in ["small resonances", mode, "echoes"])
    local.calls.clear()
    assert (
        api.put(
            "/covenant",
            json={
                "name": "fixture",
                "text": "covenant: fixture/1\n## rules\n- do not reveal: transcript\n",
                "activate": True,
            },
        ).status_code
        == 200
    )
    result = api.post(
        "/gateway/listen", json={**payload, "audio_model": select("Thinking")}
    )
    assert result.status_code == 200, result.text
    assert result.json()["listening_event"]["listening_plan"]["pass_roles"] == {}
    assert not local.calls


def test_auto_all_routes_and_dual_resident_music(client, monkeypatch):
    from oida import audio_decisions

    api, local = client
    path = api.get("/sample-tone").json()["path"]
    data = {
        "path": path,
        "route_preset": "auto-speech",
        "audio_model": select("Instruct"),
        "response_mode": "full",
    }
    for preset in ("basic", "signal", "field", "voice"):
        monkeypatch.setattr(
            audio_decisions,
            "for_listening",
            lambda *args, **kwargs: {"preset": preset, "applied": True},
        )
        result = api.post("/gateway/listen", json=data)
        assert result.status_code == 200, result.text
        plan = result.json()["listening_event"]["listening_plan"]
        assert (
            plan["resolved_preset"] == preset
            and plan["requested_preset"] == "auto-speech"
        )
        assert set(plan["pass_status"].values()) == (
            set() if preset == "signal" else {"accepted"}
        )
    local.config.resident_mode = "dual"
    options = api.get("/listening/options").json()
    music = next(p for p in options["route_presets"] if p["id"] == "music")
    assert music["pass_roles"] == {
        "caption": "fast_perception",
        "music": "music_analysis",
    }
    local.calls.clear()
    monkeypatch.setattr(
        audio_decisions,
        "for_listening",
        lambda *args, **kwargs: {"preset": "music", "applied": True},
    )
    result = api.post(
        "/gateway/listen", json={**data, "audio_model": select("Thinking")}
    )
    assert result.status_code == 400 and "fast_perception" in result.text
    assert not local.calls


def test_pass_attribution_and_missing_metadata_do_not_assign_an_engine():
    from harness.akouo.routing import evidence_level_for_report
    from harness.claim_mapper import map_report_to_claims

    report = {
        "engine": {
            "model": "combined",
            "pass_provenance": [
                {"model": "ear-A", "pass_name": "caption"},
                {"model": "ear-B", "pass_name": "music"},
            ],
        },
        "caption": {"dense": "A single sound."},
        "music": {"present": True, "description": "A repeated tone."},
    }
    results = map_report_to_claims(report)
    assert "ear-A" in results["inferred"][0]["basis"]
    assert "ear-B" in results["interpreted"][0]["basis"]
    assert "MOSS" not in str(
        map_report_to_claims({"caption": {"dense": "A wide stereo field."}})
    )
    assert (
        evidence_level_for_report({"dsp": {"sampleRate": 96000}})
        == "decoded_audio_metadata"
    )
    assert evidence_level_for_report({"dsp": {"sha256": "fixture"}}) == "metadata_only"
    assert (
        evidence_level_for_report(
            {"engine": {"profile": "stub"}, "caption": {"dense": "placeholder"}}
        )
        == "none"
    )


def test_privacy_marker_survives_owner_projection(client):
    api, _ = client
    path = api.get("/sample-tone").json()["path"]
    result = api.post("/listen-event", json={"path": path})
    assert result.status_code == 200, result.text
    command = result.json()["command_output"]
    AkouoLoader().validate("command-output", command)
    speech = next(
        c
        for c in command["claim_summary"]["inferred"]
        if "tone fades" in c["statement"]
    )
    from oida.reasoning.evidence import _is_transcript_claim

    assert "oida:perception:speech-content" in speech["evidence_refs"]
    assert _is_transcript_claim(speech)
    for card in result.json()["listening_event"]["routes"]:
        summary = card["structured"]["claim_summary"]
        speech = next(c for c in summary["inferred"] if "tone fades" in c["statement"])
        assert speech["speech_content"] is True


def test_affect_redaction_holds_for_every_output_projection():
    from oida.covenant import CovenantEngine, parse_covenant

    policy = CovenantEngine(parse_covenant("## rules\n- do not reveal: affect\n"))
    report = {
        "speech": {"present": True, "dimensions": {"emotion": "private mood"}},
        "music": {"present": True, "description": "private mood"},
        "host_observations": [
            {"category": "interpreted", "statement": "private mood", "source": "model"}
        ],
        "dsp": {"features": {"rmsDbfs": -12.0}},
    }
    raw = build_harness_output(report)
    assert "private mood" in str(raw["outputs"][0]["what_appears"])
    clean, withheld = policy.redact_command_output(raw)
    assert withheld and "private mood" not in str(clean)
    assert "0 interpreted" in clean["synthesis"]
    assert clean["outputs"][0]["listening_claims"]["measured"]
    assert "private mood" in str(raw)
    clean, withheld = policy.redact_perception(report)
    assert withheld and "private mood" not in str(clean)
    assert policy.filter_passes(["caption", "speech", "music"])[0] == ["caption"]


def test_summary_carries_requested_and_resolved_deployments(client):
    api, local = client
    path = api.get("/sample-tone").json()["path"]
    resolved = select("Instruct")
    alias = selector(find_model_spec("oida_moss", "instruct")).model_dump()
    for model in (resolved, alias):
        result = api.post(
            "/gateway/listen",
            json={
                "path": path,
                "audio_model": model,
                "privacy_mode": "incognito",
                "raw_audio_policy": "not_stored",
                "response_mode": "summary",
                "ephemeral_delivery": True,
            },
        )
        assert result.status_code == 200, result.text
        event = result.json()["listening_event"]
        assert event["pass_provenance"]
        for row in event["pass_provenance"]:
            assert row["requested_audio_model"] == model
            assert row["actual_audio_model"] == resolved
            assert (
                row["dispatch_status"] == "accepted" and row["pass_name"] == "caption"
            )
    assert len(local.calls) == 2


def test_multiple_observed_deployments_are_attributed_separately():
    from oida.accountable import listening_provenance_for_report

    report = {
        "engine": {
            "model": "ear-A",
            "pass_provenance": [
                {
                    "model": "/tmp/ear-A",
                    "provider": "local-moss",
                    "pass_name": "caption",
                    "dispatch_status": "accepted",
                },
                {
                    "model": "ear-B",
                    "provider": "other",
                    "pass_name": "music",
                    "dispatch_status": "accepted",
                },
                {
                    "model": "ear-C",
                    "provider": "other",
                    "pass_name": "speech",
                    "dispatch_status": "failed",
                },
            ],
        },
        "caption": {"dense": "A single sound."},
        "music": {"present": True, "description": "A repeated tone."},
    }
    provenance = listening_provenance_for_report(report)
    models = [
        item for item in provenance["listening_sources"] if item["kind"] == "model"
    ]
    assert [(item["provider"], item["model_id"]) for item in models] == [
        ("local-moss", "ear-A"),
        ("other", "ear-B"),
    ]
    assert {item["source_ref"] for item in provenance["corpus_lineage"]} == {
        item["id"] for item in models
    }


def test_generation_and_route_rerun_share_pre_dispatch_plan(client):
    api, local = client
    path = api.get("/sample-tone").json()["path"]
    source = api.post(
        "/listen-event", json={"path": path, "route_preset": "signal"}
    ).json()["listening_event"]
    generation = api.post("/generation/prompt", json={"event": source}).json()
    for endpoint, lineage in [
        ("/generation/relisten", {"generation_id": generation["id"]}),
        ("/listen-event/rerun", {"event": source}),
    ]:
        result = api.post(
            endpoint, json={**lineage, "path": path, "route_preset": "music"}
        )
        assert result.status_code == 200, result.text
        plan = result.json()["listening_event"]["listening_plan"]
        assert "musical-aesthetic-listening" in plan["modes"]
        assert all(mode in local.calls[-1][1] for mode in plan["modes"])


def test_context_in_planning_and_contract_drift(client, tmp_path):
    from akouo_contract import load_manifest
    from harness.akouo.manifest import drift_errors

    api, _ = client
    obj = "piano music melody"
    expected = route(
        prompt="",
        object_name=obj,
        input_type="audio_file",
        command="/listen",
        audio_inspection=False,
    )
    response = api.post(
        "/gateway/route", json={"object_listened_to": obj, "command": "/listen"}
    )
    plan = response.json()["routing_plan"]
    assert [item["mode"] for item in plan["mode_chain"]] == [
        expected[slot] for slot in ("primary", "secondary", "corrective")
    ]
    fixture = load_manifest()
    fixture["commands"][0]["chain"] = []
    fixture["evidence_ladder"][0]["level"] = "imaginary"
    (tmp_path / "akouo.manifest.json").write_text(json.dumps(fixture))
    drift = drift_errors(tmp_path)
    assert any("commands" in err for err in drift) and any(
        "evidence_ladder" in err for err in drift
    )


def test_signal_does_not_require_the_selected_checkpoint(client, tmp_path):
    api, local = client
    path = api.get("/sample-tone").json()["path"]
    (tmp_path / "MOSS-Audio-4B-Instruct" / "config.json").rename(
        tmp_path / "uninstalled.json"
    )
    payload = {
        "path": path,
        "audio_model": selector(find_model_spec("oida_moss", "instruct")).model_dump(),
    }
    result = api.post("/gateway/listen", json={**payload, "route_preset": "signal"})
    assert result.status_code == 200, result.text
    assert not result.json()["listening_event"]["listening_plan"]["pass_roles"]
    assert api.post("/gateway/listen", json=payload).status_code == 400
    assert not local.calls


def test_evidence_enum_in_openapi_and_source_schema():
    from oida.routes.models import GatewayRouteRequest
    from harness.types import AKOUO_OWNER

    schema = GatewayRouteRequest.model_json_schema()
    accepted = schema["properties"]["evidence_level"]["enum"]
    assert set(accepted) == {
        "audio_available",
        *(r["level"] for r in AKOUO_OWNER["evidence_ladder"]),
    }
    assert (
        GatewayRouteRequest(evidence_level="audio_available").evidence_level == "none"
    )
    with pytest.raises(ValueError):
        GatewayRouteRequest(evidence_level="invented")
    event_schema = (
        Path(__file__).resolve().parents[1] / "oida/schemas/listening-event.schema.json"
    )
    fields = json.loads(event_schema.read_text())["properties"]
    assert "daw_bus" in fields["source"]["properties"]["type"]["enum"]
    assert (
        fields["listening_plan"]["properties"]["contract"]["const"]
        == "oida/listening-plan/v1"
    )


def test_measured_silence_precedes_a_fabricated_caption(client, tmp_path):
    import numpy as np
    import soundfile as sf

    api, local = client
    path = tmp_path / "zero.wav"
    sf.write(path, np.zeros((16000, 2)), 16000)
    response = api.post(
        "/gateway/listen",
        json=dict(
            path=str(path),
            route_preset="basic",
            privacy_mode="incognito",
            raw_audio_policy="not_stored",
            ephemeral_delivery=True,
            audio_model=select("Instruct"),
        ),
    )
    assert response.status_code == 200, response.text
    event = response.json()["listening_event"]
    assert local.calls and event["pass_provenance"]
    assert event["reading"].startswith("Digital silence.")
    assert event["aggregate"]["primary_tags"] == ["silence"]
