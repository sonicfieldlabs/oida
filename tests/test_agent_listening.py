"""Offline, full-duplex protocol replays. No CLI, account, provider or network connection."""

import base64
import io
import json
import socket
import threading
import time
import wave
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from akouo_contract.agent_report import agent_report_errors

from oida.agent_listening import AgentListening, isolation, runtime
from oida.agent_listening.__main__ import main
from oida.agent_listening.contracts import MODELS, Packet, Refusal, digest
from oida.agent_listening.protocol import Deadline, Wire

USAGE = {"inputTokens": 103, "outputTokens": 17, "totalTokens": 120}
CALIBRATION = "HHLHLLHL"
REPORT = {
    "claims": [{"statement": "A brief pulse.", "confidence": "low", "category": "interpreted"}],
    "limitations": ["Origin unclear."],
}


def signal(channels=1, width=2, rate=8000, frames=8001):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as stream:
        stream.setparams((channels, width, rate, frames, "NONE", ""))
        stream.writeframes(bytes(channels * width * frames))
    return buf.getvalue()


def options(model, effort):
    return [
        dict(
            id=key,
            type="select",
            currentValue=value,
            options=[dict(value=item) for item in choices],
        )
        for key, value, choices in (
            ("model", model, ["other", MODELS["antigravity"], "gemini-auto"]),
            ("thought_level", effort, ["medium", "high"]),
            ("mode", "default", ["default", "auto"]),
        )
    ]


class Replay:
    """Only the process is substituted. Bytes go through the genuine RPC parser."""

    def __init__(self, harness, root):
        self.harness = harness
        self.root = root
        self.acp = harness == "antigravity"
        self.model = MODELS[harness]
        self.target = None
        self.commands = []
        self.turns = []
        self.case = ""
        self.calibrating = True
        self.errors = []
        self.text = json.dumps(REPORT)
        self.cancel = threading.Event()
        self.usage = USAGE.copy()
        self.auth = root / isolation.AUTH[harness]
        self.auth.write_text("fixture only")
        self.auth.chmod(0o600)
        self.path = root / (harness + ".json")
        self.settings = dict(
            enabled=True,
            executable="/fixture",
            auth_file=str(self.auth),
            sha256="a" * 64,
            calls=10,
            audio_ms=80_000,
            tokens=10_000,
            tokens_per_turn=1000,
            deadline_seconds=3,
        )
        self.configure()
        self.service = AgentListening(root)
        self.wav = signal() + b"PRIVATE RIFF TAG"

    def configure(self, **changes):
        self.settings.update(changes)
        self.path.write_text(json.dumps(self.settings))
        self.path.chmod(0o600)

    @contextmanager
    def process(self, harness, settings, effort, check):
        assert harness == self.harness
        self.sid = str(uuid4())
        self.thread, self.turn = str(uuid4()), str(uuid4())
        self.effort = effort
        self.active = "other"
        client, peer = socket.socketpair()
        worker = threading.Thread(target=self.serve, args=(peer,), daemon=True)
        with client:
            worker.start()
            try:
                yield (
                    SimpleNamespace(stdin=client, stdout=client),
                    "/empty",
                    settings.revision(harness),
                )
            finally:
                client.shutdown(socket.SHUT_RDWR)
                worker.join(2)
                assert not worker.is_alive()
                assert not self.errors

    def serve(self, peer):
        with peer, peer.makefile("rb") as lines:
            try:
                for raw in lines:
                    msg = json.loads(raw)
                    method, params = msg["method"], msg.get("params", {})
                    self.commands.append((method, params))
                    if method == "initialized":
                        continue
                    if method in ("turn/interrupt", "session/cancel"):
                        if self.acp:
                            ack = dict(
                                jsonrpc="2.0",
                                id=self.prompt_id,
                                result=dict(stopReason="cancelled"),
                            )
                        else:
                            ack = dict(id=msg["id"], result={})
                        peer.sendall(json.dumps(ack).encode() + b"\n")
                        continue
                    if self.acp:
                        assert msg["jsonrpc"] == "2.0"
                    events = self.acp_events if self.acp else self.codex_events
                    for event in events(method, params, msg["id"]):
                        if self.acp:
                            event["jsonrpc"] = "2.0"
                        peer.sendall(json.dumps(event).encode() + b"\n")
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                self.errors.append(exc)

    @property
    def answer(self):
        if self.calibrating:
            return json.dumps({"sequence": "HHHHHHHH" if self.case == "bad_probe" else CALIBRATION})
        return self.text

    def codex_events(self, method, params, serial):
        case = self.case
        if method == "initialize":
            assert params["capabilities"]["experimentalApi"]
            result = dict(codexHome="/empty", userAgent="oida/0.179.0 fixture")
            if case == "version":
                result["userAgent"] = "oida/1.0 bad"
        elif method == "account/read":
            assert params == {"refreshToken": False}
            result = dict(
                account={"type": "chatgpt", "workspaceName": "private-name"},
                userId="changed" if case == "account" else "private-id",
            )
        elif method == "model/list":
            if params["cursor"] is None:
                result = dict(data=[], nextCursor="page2")
            else:
                model = dict(
                    model=self.model,
                    hidden=False,
                    inputModalities=["text"] if case == "no_audio" else ["text", "audio"],
                    supportedReasoningEfforts=[dict(reasoningEffort=e) for e in ("medium", "high")],
                    defaultReasoningEffort="medium",
                )
                result = dict(
                    data=[model, model] if case == "ambiguous" else [model],
                    nextCursor="page2" if case == "loop" else None,
                )
        elif method == "thread/start":
            assert params["approvalPolicy"] == "never" and params["ephemeral"]
            assert params["isolatedDynamicTools"] and params["dynamicTools"] == []
            assert not params["allowProviderModelFallback"]
            target = dict(
                model=self.model,
                modelProvider="openai",
                reasoningEffort="high" if case == "effort" else self.effort,
            )
            thread = dict(
                target, id=self.thread, turns=[], environments=[], ephemeral=case != "reuse"
            )
            result = dict(
                target,
                thread=thread,
                instructionSources=[],
                isolatedDynamicTools=True,
                approvalPolicy="never",
                sandbox={"type": "readOnly", "networkAccess": False},
            )
            if case == "prior_tool":
                yield dict(id=99, method="item/commandExecution/requestApproval", params={})
            if case == "revoke":
                self.path.unlink()
        else:
            assert method == "turn/start" and params["threadId"] == self.thread
            self.turns.append(params["input"])
            if case == "rpc":
                yield dict(id=True, result={})
                return
            binding = dict(threadId=self.thread, turnId=self.turn)
            item = dict(type="agentMessage", id="result", phase="final_answer", text=self.answer)
            if case == "cancel_unacknowledged":
                self.cancel.set()
                return
            # Early, correlated notifications before the turn/start acknowledgement.
            yield dict(method="item/completed", params=dict(binding, item=item))
            yield dict(id=serial, result=dict(turn=dict(id=self.turn, status="inProgress")))
            if case in ("cancel", "timeout"):
                return
            if case == "tools":
                yield dict(
                    method="item/started", params=dict(binding, item={"type": "mcpToolCall"})
                )
            if case == "reroute":
                yield dict(method="model/rerouted", params=dict(binding, toModel="other"))
            if case == "foreign":
                binding["threadId"] = "unknown"
            if self.usage is not None:
                yield dict(
                    method="thread/tokenUsage/updated",
                    params=dict(binding, tokenUsage={"total": self.usage}),
                )
            terminal = dict(
                id=self.turn, status="interrupted" if case == "partial" else "completed"
            )
            yield dict(
                method="turn/completed", params=dict(threadId=binding["threadId"], turn=terminal)
            )
            return
        yield dict(id=serial, result=result)

    def acp_events(self, method, params, serial):
        case = self.case
        if method == "initialize":
            assert params["clientCapabilities"] == {}
            result = dict(
                protocolVersion=1,
                agentInfo=dict(
                    name="Antigravity ACP Server", version="2" if case == "version" else "1.6.2"
                ),
                agentCapabilities=dict(
                    promptCapabilities={"audio": case != "no_audio"},
                    sessionCapabilities=dict(list={}, close={}),
                ),
            )
        elif method == "session/list":
            result = {"sessions": ["past"] if case == "reuse" else []}
        elif method == "session/new":
            assert params == dict(cwd="/empty", mcpServers=[])
            variants = [
                "other-high",
                self.model + "-medium",
                self.model + "-high",
                "gemini-auto-high",
            ]
            if case == "ambiguous":
                variants.append(variants[1])
            result = dict(
                sessionId=self.sid,
                configOptions=options("other", "high"),
                models=dict(
                    currentModelId="other-high", availableModels=[dict(modelId=x) for x in variants]
                ),
                _meta={
                    "antigravity": {
                        "tier": {
                            "id": "changed" if case == "account" else "private-id",
                            "name": "Google AI Pro",
                        }
                    }
                },
            )
        else:
            assert params["sessionId"] == self.sid

            def event(kind, **kwargs):
                return dict(
                    method="session/update",
                    params=dict(
                        sessionId="wrong" if case == "foreign" else self.sid,
                        update=dict(sessionUpdate=kind, **kwargs),
                    ),
                )

            if method == "session/set_config_option":
                if params["configId"] == "model":
                    self.active = params["value"]
                effort = (
                    "high" if case == "effort" or params["configId"] == "model" else params["value"]
                )
                result = dict(configOptions=options(self.active, effort))
                if case == "prior_tool":
                    yield dict(method="session/request_permission", id=90, params={})
                if case == "revoke":
                    self.path.unlink(missing_ok=True)
            elif method == "session/prompt":
                self.prompt_id = serial
                self.turns.append(params["prompt"])
                if case in ("cancel", "timeout"):
                    if case == "cancel":
                        self.cancel.set()
                    return
                for chunk in (self.answer[:5], self.answer[5:]):
                    yield event(
                        "agent_message_chunk",
                        content=dict(type="text", text=chunk),
                        messageId="item",
                    )
                if case == "reroute":
                    yield event("config_option_update", configOptions=options("other", "medium"))
                if case == "tools":
                    yield event("tool_call")
                if case == "rpc":
                    serial += 99
                result = dict(
                    stopReason="max_tokens" if case == "partial" else "end_turn", usage=self.usage
                )
            else:
                assert method == "session/close"
                result = {}
        yield dict(id=serial, result=result)

    def request(self, **fields):
        return (
            dict(
                self.target,
                operation="listen1",
                source_id="private-source",
                bus_id="private-bus",
                source_sha256=digest(self.wav),
                allow_speech=True,
                allow_external_audio=True,
            )
            | fields
        )

    def listen(self, *, authorize=lambda _: True, **fields):
        return self.service.listen(
            self.request(**fields), self.wav, authorize=authorize, cancelled=self.cancel.is_set
        )

    def qualify(self):
        result = self.service.probe(self.target, "calibration", allow_synthetic_audio=True)
        assert result["status"] == "completed", result
        assert not self.service.status()["models"]
        self.configure(approved_probes=["calibration"])
        self.calibrating = False
        self.commands.clear()
        self.turns.clear()


@pytest.fixture(params=["codex", "antigravity"])
def replay(tmp_path, monkeypatch, request):
    station = Replay(request.param, tmp_path.resolve())
    monkeypatch.setattr(runtime, "isolated", station.process)
    monkeypatch.setattr(runtime, "synthetic_probe", lambda: (signal(frames=1000), CALIBRATION))
    assert station.service.status()["models"] == [] and not station.commands
    catalog = station.service.discover(station.harness)
    assert catalog["status"] == "ready", catalog
    assert not station.turns and "private" not in json.dumps(catalog)
    first, other = catalog["models"]
    assert not first.pop("qualified") and not other["qualified"]
    station.target = first
    station.commands.clear()
    return station


@pytest.fixture
def qualified(replay):
    replay.qualify()
    return replay


def test_disabled_defaults_do_not_create_state_or_launch(tmp_path, monkeypatch, capsys):
    root = tmp_path / "does-not-exist"
    monkeypatch.setattr(runtime, "isolated", lambda *a: pytest.fail("unexpected process"))
    assert main(["--root", str(root), "status"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "disabled"
    assert AgentListening(root).discover("codex")["error"] == "disabled"
    assert not root.exists()


def test_explicit_verified_probe_and_separate_approval(replay):
    assert replay.listen()["error"] == "unqualified_target"
    assert replay.service.probe(replay.target, "trial")["status"] == "refused"
    assert not replay.commands
    replay.case = "bad_probe"
    result = replay.service.probe(replay.target, "trial", allow_synthetic_audio=True)
    assert result["error"] == "probe_mismatch"
    replay.configure(approved_probes=["trial"])
    assert replay.listen()["error"] == "unqualified_target"
    assert not replay.service.status()["models"]


def test_single_audio_delivery_with_minimal_evidence_and_replay_prevention(qualified):
    s = qualified
    assert s.service.discover(s.harness)["models"][0]["qualified"] is True
    result = s.listen(
        focus_question="Private question",
        identity="Private orientation",
        memory="Private memory",
        allow_external_text=True,
        allow_external_memory=True,
    )
    assert result["status"] == "completed", result
    assert not agent_report_errors(result["report"])
    receipt = result["receipt"]
    assert receipt["usage"] == USAGE and receipt["audio_ms"] == 1001
    assert receipt["requested"] == s.target and receipt["reservation"] == "settled"
    assert receipt["audio"]["source_sha256"] != receipt["audio"]["submitted_sha256"]
    (prompt,) = s.turns
    text, block = prompt
    assert block["type"] == "audio" and text["type"] == "text"
    encoded = block["data"] if s.acp else block["url"].removeprefix("data:audio/wav;base64,")
    assert base64.b64decode(encoded) == signal()
    assert "Private question" in text["text"] and "Private memory" in text["text"]
    assert "private-source" not in str(prompt) and "private-bus" not in str(prompt)
    record = AgentListening(s.root).ledger.receipt("listen1")
    assert record["usage"] == receipt["usage"] and record["requested"] == receipt["requested"]
    assert "audio" not in record and "identity_sha256" not in record
    assert receipt["identity_sha256"] == digest(b"Private orientation")
    persisted = (s.root / "usage.sqlite3").read_bytes()
    for value in (
        b"private-id",
        b"private-source",
        b"private-bus",
        b"Private question",
        b"Private memory",
        b"Private orientation",
        b"A brief pulse",
        b"data:audio",
        digest(s.wav).encode(),
        digest(b"Private orientation").encode(),
    ):
        assert value not in persisted
    s.service = AgentListening(s.root)
    s.commands.clear()
    assert s.listen()["error"] == "operation_replayed"
    assert not s.commands


@pytest.mark.parametrize(
    "patch",
    [
        dict(allow_external_audio=False),
        dict(allow_speech=False),
        dict(allow_speech="true"),
        dict(focus_question="which?"),
        dict(identity="identity"),
        dict(memory="past", allow_external_memory=True),
        dict(memory="past", allow_external_text=True),
        dict(source_sha256="a" * 64),
        dict(bus_id="/path"),
        dict(model_id="auto"),
        dict(effort="high"),
        dict(deployment_id="7" * 64),
        dict(transcript="untrusted"),
        dict(operation="../outside"),
    ],
)
def test_no_process_without_exact_grants_and_qualification(qualified, patch):
    assert qualified.listen(**patch)["status"] == "refused"
    assert not qualified.commands


def test_owner_denial_and_revocation(qualified):
    s = qualified
    assert s.listen(authorize=lambda _: 1)["error"] == "owner_denied" and not s.commands
    checks = iter((True, False))
    assert s.listen(authorize=lambda _: next(checks))["error"] == "owner_denied"
    assert not s.turns


@pytest.mark.parametrize(
    "case",
    ["version", "reuse", "effort", "account", "no_audio", "ambiguous", "prior_tool", "revoke"],
)
def test_disallow_before_audio(qualified, case):
    qualified.case = case
    result = qualified.listen()
    assert result["status"] in ("refused", "cancelled"), result
    assert result["receipt"]["submitted"] is False and not qualified.turns


@pytest.mark.parametrize(
    "case", ["foreign", "tools", "partial", "reroute", "rpc", "cancel", "timeout"]
)
def test_no_output_on_failed_or_ambiguous_completion(qualified, case, monkeypatch):
    s = qualified
    s.case = case
    if case == "cancel" and not s.acp:
        read = Wire.read

        def stop_after_turn_id(wire):
            value = read(wire)
            if "turn" in value.get("result", {}):
                s.cancel.set()
            return value

        monkeypatch.setattr(Wire, "read", stop_after_turn_id)
    if case == "timeout":
        s.configure(deadline_seconds=1)
    result = s.listen()
    assert result["report"] is None and result["error"], result
    assert result["receipt"]["submitted"] and len(s.turns) == 1
    if case in ("cancel", "timeout"):
        assert result["status"] == ("cancelled" if case == "cancel" else "timeout")
        assert ("session/cancel" if s.acp else "turn/interrupt") in dict(s.commands)
        assert result["receipt"]["cancellation"] == "acknowledged"
    if case != "partial":
        assert result["receipt"]["reservation"] == "held"
        s.cancel.clear()
        assert s.listen(operation="retry")["error"] == "reservation_pending"


@pytest.mark.parametrize("mode", ["missing", "negative", "excessive", "malformed", "duplicate"])
def test_usage_and_structured_output(qualified, mode):
    s = qualified
    if mode == "missing":
        s.usage = None
    elif mode == "negative":
        s.usage.update(totalTokens=-5)
    elif mode == "excessive":
        s.usage.update(inputTokens=1000, totalTokens=1017)
    elif mode == "duplicate":
        s.text = '{"claims":[],' + json.dumps(REPORT)[1:]
    else:
        s.text = json.dumps(dict(REPORT, listener_id="fabricated"))
    result = s.listen()
    assert result["status"] == "failed" and result["report"] is None
    if mode == "excessive":
        assert result["receipt"]["usage"]["totalTokens"] == 1017
    if mode in ("missing", "negative"):
        assert result["receipt"]["reservation"] == "held"


def test_login_rotation_and_limits(qualified):
    s = qualified
    s.configure(calls=1)
    assert s.listen()["error"] == "budget_exceeded" and not s.commands
    s.configure(calls=2)
    s.auth.write_text("new login")
    assert s.listen()["error"] == "unqualified_target" and not s.commands
    assert s.service.status()["models"] == []


def test_owner_cli_and_private_storage(qualified, tmp_path, capsys):
    s = qualified
    wav, grant = s.root / "audio.wav", s.root / "grant.json"
    wav.write_bytes(s.wav)
    grant.write_text(json.dumps(s.request()))
    args = ["--root", str(s.root), "listen", "--grant", str(grant), "--wav", str(wav)]
    grant.chmod(0o644)
    assert main(args) == 1 and not s.commands
    capsys.readouterr()
    grant.chmod(0o600)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "completed"


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"data",
        signal(channels=3),
        signal(width=3),
        signal(rate=96000),
        signal(frames=0),
        signal(frames=480001),
        signal()[:-4],
    ],
)
def test_invalid_waveforms(raw):
    with pytest.raises(Refusal):
        Packet.prepare(raw, digest(raw))


def test_clean_sandbox_settings_and_local_only_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated")
    for harness, name in isolation.AUTH.items():
        home = tmp_path / harness
        home.mkdir()
        auth = tmp_path / name
        auth.write_text("synthetic stub")
        cwd, env, argv = isolation.prepare(home, harness, auth, "medium", 1111)
        assert "OPENAI_API_KEY" not in env and env["PATH"] == ""
        assert env["HOME"] == str(home) and env["HTTPS_PROXY"] == "http://127.0.0.1:1111"
        assert "--stdio" in argv and cwd.is_relative_to(home)
        assert list(home.rglob(name))[0].is_symlink()
        assert "(deny default)" in isolation._BASE and "process-fork" not in isolation._BASE
        if harness == "antigravity":
            policy = json.loads(next(home.rglob("settings.json")).read_text())
            assert policy["historySize"] == 0 and "mcp(*)" in policy["permissions"]["deny"]
        else:
            assert "features.shell_tool = false" in (home / "config.toml").read_text()


def test_duplicate_rpc_fields_and_blocked_pipe():
    a, b = socket.socketpair()
    with a, b:
        wire = Wire(
            SimpleNamespace(stdin=a, stdout=a), Deadline(time.monotonic() + 0.1, lambda: False)
        )
        b.sendall(b'{"id":1,"id":2}\n')
        with pytest.raises(Refusal, match="duplicate_key"):
            wire.read()
        with pytest.raises(Refusal, match="timeout"):
            wire.send({"body": "x" * 2_000_000})


def test_cancel_before_turn_acknowledgement_and_cursor_loop(tmp_path, monkeypatch):
    replay = Replay("codex", tmp_path.resolve())
    monkeypatch.setattr(runtime, "isolated", replay.process)
    monkeypatch.setattr(runtime, "synthetic_probe", lambda: (signal(frames=1000), CALIBRATION))
    replay.case = "loop"
    assert replay.service.discover("codex")["error"] == "incomplete_catalog"
    replay.case = ""
    replay.target = replay.service.discover("codex")["models"][0]
    replay.target.pop("qualified")
    replay.qualify()
    replay.case = "cancel_unacknowledged"
    result = replay.listen()
    assert result["status"] == "cancelled" and result["receipt"]["reservation"] == "held"
    assert "turn/interrupt" not in dict(replay.commands)


def test_synthetic_challenge_contains_real_distinct_frequency_classes():
    raw, expected = runtime.synthetic_probe()
    assert set(expected) == set("HL") and len(expected) == 8
    assert Packet.prepare(raw, digest(raw)).audio_ms == 4800


def test_simultaneous_operation_claims_have_one_winner(qualified):
    from concurrent.futures import ThreadPoolExecutor

    s = qualified
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: s.listen(), range(2)))
    assert sorted(result["status"] for result in outcomes) == ["completed", "refused"]
    assert len(s.turns) == 1
    assert "operation_replayed" in [result["error"] for result in outcomes]


@pytest.mark.parametrize("harness", ["codex", "antigravity"])
def test_sandbox_profile_with_only_inert_system_binary(harness, tmp_path):
    import sys
    from pathlib import Path

    if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").is_file():
        pytest.skip("macOS sandbox profile")
    # /usr/bin/true ignores all options. No agent or real login is involved.
    dummy = Path("/usr/bin/true")
    s = Replay(harness, tmp_path.resolve())
    s.configure(executable=str(dummy), sha256=digest(dummy.read_bytes()))
    check = Deadline(time.monotonic() + 4, lambda: False)
    settings = isolation.Settings.read(s.root, harness)
    with isolation.isolated(harness, settings, "medium", check) as (process, cwd, revision):
        assert revision == settings.revision(harness)
        assert process.wait(timeout=3) == 0
    assert not cwd.exists()
    assert s.auth.read_text() == "fixture only"
    s.configure(sha256="0" * 64)
    with pytest.raises(Refusal, match="binary_changed"):
        isolation.Settings.read(s.root, harness).binary()


def test_final_disclosure_must_still_be_authorized(qualified):
    s = qualified
    checks = iter((True, True, False))
    result = s.listen(authorize=lambda _: next(checks))
    assert result["error"] == "owner_denied" and result["report"] is None
    assert len(s.turns) == 1 and result["receipt"]["reservation"] == "settled"


def test_reconciliation_cannot_replay_an_operation_or_invent_a_result(qualified):
    s = qualified
    s.usage = None
    assert s.listen()["receipt"]["reservation"] == "held"
    with pytest.raises(Refusal, match="terminal_evidence"):
        s.service.ledger.reconcile("listen1", 100)
    with s.service.ledger.lease(s.harness), pytest.raises(Refusal, match="reservation_pending"):
        s.service.ledger.reconcile("listen1", 100, confirmed_terminal=True)
    record = s.service.ledger.reconcile("listen1", 100, confirmed_terminal=True)
    assert record["status"] == "failed" and record["reservation"] == "settled"
    assert "report" not in record and record["operator_reported_tokens"] == 100
    assert s.listen()["error"] == "operation_replayed"
    s.usage = USAGE
    assert s.listen(operation="fresh")["status"] == "completed"


@pytest.mark.parametrize("limit", [dict(audio_ms=1125), dict(tokens=1119)])
def test_cumulative_admission_includes_probe_before_same_harness_listen(qualified, limit):
    qualified.configure(**limit)
    assert qualified.listen()["error"] == "budget_exceeded"
    assert not qualified.commands


def test_no_grant_for_new_binary_or_world_readable_settings(qualified):
    s = qualified
    s.configure(sha256="9" * 64)
    assert s.listen()["error"] == "unqualified_target" and not s.commands
    s.path.chmod(0o644)
    assert s.service.status()["status"] == "disabled"
    assert s.service.discover(s.harness)["error"] == "private_storage_required"
    assert not s.commands


def test_no_network_for_unknown_relay_destinations(monkeypatch):
    outbound = []
    monkeypatch.setattr(
        isolation.socket, "create_connection", lambda *args, **kw: outbound.append(args)
    )
    with isolation.relay("codex") as port, socket.socket() as client:
        client.settimeout(2)
        client.connect(("127.0.0.1", port))
        client.sendall(b"CONNECT example.invalid:443 HTTP/1.1\r\n\r\n")
        try:
            assert client.recv(1024) == b""
        except ConnectionResetError:
            pass
    assert not outbound
