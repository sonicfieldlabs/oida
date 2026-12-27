"""Offline contracts for MCP, workspace admission and the documented client defaults."""

import asyncio
import json
import os
import re
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from harness import http_client
from oida import mcp_server as mcp
from oida.reasoning.providers.base import JsonResponse
from oida.routes.models import GatewayListenRequest, GatewayWindowRequest, ListenEventRequest
from oida.source_api import AcquisitionRequest, ScheduledAcquisitionRequest


def test_mcp_route_and_options_and_listen_are_typed():
    options = {"route_presets": [{"id": "basic"}], "controls": {"selectable_modes": ["mode-a"]},
               "models": [{"id": "installed"}]}
    with patch.object(mcp, "get_json", side_effect=[{}, options]) as get:
        result = asyncio.run(mcp.oida_capabilities(include_listening_options=True))
    assert result == {"listening_options": options}
    assert [args.args[1] for args in get.call_args_list] == ["/gateway/capabilities", "/listening/options"]
    tools = {tool.name: tool.inputSchema for tool in asyncio.run(mcp.MCP.list_tools())}
    props = tools["oida_listen"]["properties"]
    assert props["response_mode"]["default"] == "summary"
    assert props["focus_question"]["anyOf"][0]["maxLength"] == 4096
    assert tools["oida_route"]["properties"]["evidence_level"]["default"] == "none"
    selector = {"model_id": "instruct", "provider_id": "oida_moss", "deployment_id": "audio-123"}
    refusal = {"outcome": "refused", "listening_event": None}
    with patch.object(mcp, "post_json", return_value=refusal) as post:
        asyncio.run(mcp.oida_route())
        assert post.call_args.args[2]["evidence_level"] == "none"
        result = asyncio.run(mcp.oida_listen(
            path="fixture.wav", audio_model=selector, listening_mode="mode-a",
            response_mode="full", focus_question="  What changes?  ",
        ))
        assert result == refusal
        args = post.call_args.args
        assert args[1] == "/gateway/listen"
        sent = GatewayListenRequest.model_validate(args[2])
        assert sent.audio_model.model_dump() == selector
        assert sent.listening_mode == "mode-a"
        assert sent.focus_question == "What changes?"
        assert sent.response_mode == "full" and not sent.consent_granted
        asyncio.run(mcp.oida_listen(path="next.wav", focus_question="   "))
        body = post.call_args.args[2]
        assert body["response_mode"] == "summary"
        assert all(key not in body for key in ("listening_mode", "audio_model", "model_id", "focus_question"))
        with pytest.raises(ValueError):
            asyncio.run(mcp.oida_listen(path="fixture.wav", model_id="other", audio_model=selector))
        with pytest.raises(ValidationError):
            asyncio.run(mcp.oida_listen(path="fixture.wav", audio_model={**selector, "extra": True}))
        assert post.call_count == 3


def test_mcp_grants_are_strict_and_live_capture_has_its_own_selection():
    selector = {"model_id": "instruct", "provider_id": "oida_moss", "deployment_id": "audio-123"}
    with patch.object(mcp, "post_json", return_value={}) as post:
        with pytest.raises(ValidationError, match="evidence level"):
            asyncio.run(mcp.oida_route(evidence_level="invalid"))
        with pytest.raises(ValidationError):
            asyncio.run(mcp.oida_listen(path="fixture.wav", consent_granted="true"))
        with pytest.raises(ValueError, match="analyze"):
            asyncio.run(mcp.oida_live("start", audio_model=selector))
        post.assert_not_called()
        asyncio.run(mcp.oida_route(evidence_level="audio_available"))
        assert post.call_args.args[2]["evidence_level"] == "none"
        asyncio.run(mcp.oida_live("start", consent_granted=True))
        assert post.call_args.args[2]["consent_granted"] is True
        asyncio.run(mcp.oida_live("capture", session_id="fixture", analyze=True, audio_model=selector,
                                   listening_mode="mode-a", focus_question="  What changed?  "))
        body = post.call_args.args[2]
        assert body["consent_granted"] is False
        assert body["audio_model"] == selector and body["listening_mode"] == "mode-a"
        assert body["focus_question"] == "What changed?"
        asyncio.run(mcp.oida_listen(path="fixture.wav", consent_granted=True))
        assert post.call_args.args[2]["consent_granted"] is True


def test_mcp_remember_only_accepts_full_retainable_events():
    full = dict(id="event", privacy_mode="session", raw_audio_policy="external_ref",
                listening_context={}, listening_provenance={}, source={}, segment={}, aggregate={}, routes=[])
    with patch.object(mcp, "post_json", return_value={}) as post:
        for change in ({"representation": "summary"}, {"retention_allowed": False},
                       {"privacy_mode": "incognito"}, {"routes": None}):
            with pytest.raises(ValueError, match="retainable"):
                asyncio.run(mcp.oida_remember({**full, **change}))
        post.assert_not_called()
        asyncio.run(mcp.oida_remember(full))
        assert post.call_args.args[1] == "/memory/remember"


def test_dashboard_history_carries_full_events_and_summary_bodies_cannot_authorize_writes(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from oida import server
    from oida.retention import has_full_event

    for key in os.environ.copy():
        if key.startswith(("OIDA_", "HMM_", "AEAR_", "KHIPU_WORKSPACE_", "TELAR_WORKSPACE_", "LISTENINGSTACK_WORKSPACE_")):
            monkeypatch.delenv(key)
    for key in ("OIDA_DATA_DIR", "OIDA_AUDIO_DIR", "OIDA_TRIAL_DIR", "AKOUSMATA_PATH", "LISTENINGSTACK_RESOURCE_DIR"):
        monkeypatch.setenv(key, str(tmp_path / key))
    monkeypatch.setenv("AKOUSMATA_WATCHER", "0")
    monkeypatch.setenv("OIDA_MOSS_PREWARM", "0")
    monkeypatch.setattr(server, "scan_moss_models", lambda *args, **kwargs: [])
    # These routes use no app lifespan. Leave the process-wide MCP session
    # manager available to the integration test that exercises its startup.
    with closing(TestClient(server.create_app(profile="stub"), base_url="http://127.0.0.1")) as client:
        path = client.get("/sample-tone").json()["path"]
        body = {"path": path, "route_preset": "signal", "consent_granted": False}
        private = client.post("/listen-event", json={**body, "privacy_mode": "incognito"}).json()
        assert private["retention_allowed"] is False and private["listening_event"]
        result = client.post("/listen-event", json=body).json()
        assert result["retention_allowed"] is True and has_full_event(result["listening_event"])
        events = [event for session in client.get("/sessions").json()["sessions"] for event in session["events"]]
        assert [event["id"] for event in events] == [result["listening_event"]["id"]]
        assert has_full_event(events[0])
        summary = client.post("/gateway/listen", json=body).json()["listening_event"]
        assert summary["representation"] == "summary"
        for endpoint in ("/memory/remember", "/generation/prompt"):
            assert client.post(endpoint, json={"event": summary}).status_code == 400
        saved = client.post("/memory/remember", json={"event": events[0]})
        assert saved.status_code == 200 and saved.json()["trace"]["id"]


def test_mcp_editor_requires_current_complete_document_and_supports_legacy_sha():
    digest = "a" * 64
    current = {"sha256": digest, "truncated": False, "max_characters": 2}
    with patch.object(mcp, "get_json", return_value=current), patch.object(mcp, "put_json") as put:
        def save(text, **kwargs):
            return asyncio.run(mcp.oida_listening_identity(action="set", text=text, **kwargs))

        with pytest.raises(ValueError, match="revision"):
            save("")
        with pytest.raises(ValueError, match="changed"):
            save("", expected_sha256="b" * 64)
        with pytest.raises(ValueError, match="character limit"):
            save("🍃🍃🍃", expected_sha256=digest)
        current["truncated"] = True
        with pytest.raises(ValueError, match="Read-only"):
            save("", expected_sha256=digest)
        put.assert_not_called()
        current["truncated"] = False
        save("🍃🍃", expected_sha256=digest)
        assert put.call_args.args[2] == {"text": "🍃🍃", "expected_sha256": digest}
        current["document_sha256"] = "b" * 64
        with pytest.raises(ValueError, match="changed"):
            save("", expected_document_sha256=digest)
        assert put.call_count == 1


@pytest.fixture
def owner(monkeypatch):
    for key in os.environ.copy():
        if key.startswith(("KHIPU_WORKSPACE_", "LISTENINGSTACK_WORKSPACE_", "TELAR_WORKSPACE_")):
            monkeypatch.delenv(key)
    monkeypatch.setattr(http_client, "_owners", {})
    owner = {"contract": "centaur/owner-identity/v1", "owner": "oida", "mode": "workspace",
             "workspace_id": "fixture", "generation": "one", "binding": "a" * 64}
    requests = []

    def request(self, method, url, **kwargs):
        if url.endswith("/owner/identity"):
            assert method == "GET" and "payload" not in kwargs
            assert not any(k.startswith("X-Khipu") for k in kwargs["headers"])
            return JsonResponse(200, dict(owner), {})
        requests.append((method, url, kwargs))
        return JsonResponse(200, {"ok": True}, {})

    monkeypatch.setattr(http_client.UrllibJsonTransport, "request", request)
    return owner, requests


def test_harness_requires_explicit_intended_workspace_and_fences_changed_owner(owner, monkeypatch):
    identity, requests = owner
    url = "http://127.0.0.1:8765"
    for value in (None, "wrong"):
        if value:
            monkeypatch.setenv("KHIPU_WORKSPACE_ID", value)
        with pytest.raises(ValueError, match="workspace"):
            http_client.post_json(url, "/gateway/listen", {})
    assert not requests
    monkeypatch.setenv("KHIPU_WORKSPACE_ID", "fixture")
    monkeypatch.setenv("OIDA_AUTH_TOKEN", "fixture-token")
    monkeypatch.setenv("KHIPU_WORKSPACE_GENERATION", "two")
    with pytest.raises(ValueError, match="workspace"):
        http_client.get_json(url, "/listening")
    monkeypatch.setenv("KHIPU_WORKSPACE_GENERATION", "one")
    monkeypatch.setenv("TELAR_WORKSPACE_BINDING", "b" * 64)
    with pytest.raises(ValueError, match="workspace"):
        http_client.put_json(url, "/listening", {})
    assert not requests
    monkeypatch.delenv("TELAR_WORKSPACE_BINDING")
    expected = {"Authorization": "Bearer fixture-token", "X-Khipu-Workspace": "fixture",
                "X-Khipu-Generation": "one", "X-Khipu-Binding": "a" * 64}
    assert http_client.get_json(url, "/listening")["ok"]
    assert requests[-1][2]["headers"] == {"Authorization": "Bearer fixture-token"}
    identity["pid"] = 42
    http_client.post_json(url, "/gateway/listen", {})
    http_client.put_json(url, "/listening", {})
    http_client.get_json(url, "/owner/changes")
    assert all(req[2]["headers"] == expected for req in requests[1:])
    identity["binding"] = "b" * 64
    with pytest.raises(ValueError, match="owner changed"):
        http_client.post_json(url, "/gateway/listen", {})
    assert len(requests) == 4


def test_harness_standalone_pins_binding_without_headers(owner):
    identity, requests = owner
    identity.update(mode="legacy", workspace_id=None, generation=None)
    url = "http://127.0.0.1:8765"
    http_client.post_json(url, "/gateway/listen", {})
    assert not any(k.startswith("X-Khipu") for k in requests[0][2]["headers"])
    identity["binding"] = "c" * 64
    with pytest.raises(ValueError):
        http_client.get_json(url, "/listening")
    assert len(requests) == 1


def test_source_admission_examples_match_the_endpoint_contracts():
    docs = (Path(__file__).parents[1] / "docs/source-admission.md").read_text()
    section = docs.split("### Dashboard listening selection")[1]
    for route, model in [("/gateway/listen", GatewayListenRequest),
                         ("/gateway/listen-window", GatewayWindowRequest),
                         ("/sources/capture/{source_id}/listen", AcquisitionRequest),
                         ("/sources/capture/{source_id}/jobs", ScheduledAcquisitionRequest)]:
        assert f"| `POST {route}` | `{model.model_fields['response_mode'].default}`" in section
    assert "response_mode" not in ListenEventRequest.model_fields
    example = json.loads(re.search(r"```json\n(.*?)\n```", section, re.S)[1])
    req = GatewayWindowRequest.model_validate(example)
    assert req.seconds == GatewayWindowRequest(path=req.path).seconds == 10
    assert GatewayWindowRequest(path=req.path, seconds=60).seconds == 60
    assert "maximum 60 seconds" in section
    with pytest.raises(ValidationError):
        GatewayWindowRequest(path=req.path, seconds=60.1)
    for acquisition in ("capture-001", "queued-001"):
        payload = json.loads(next(line for line in docs.splitlines() if line.startswith('{"acquisition_id":"' + acquisition + '"')))
        model = AcquisitionRequest if acquisition == "capture-001" else ScheduledAcquisitionRequest
        assert model.model_validate(payload).response_mode == "full"
