"""Text-only Codex completion must belong to the requested isolated turn."""

import json
from contextlib import contextmanager

import pytest

from oida.reasoning.providers import codex
from test_reasoning_providers import provider_request


class Transcript:
    def __init__(self):
        self.target = dict(model="model-a", modelProvider="openai", reasoningEffort="medium")
        self.thread = dict(self.target, id="thread", ephemeral=True, turns=[], environments=[])
        self.started = dict(
            self.target,
            sessionId="session",
            thread=self.thread,
            approvalPolicy="never",
            sandbox=dict(type="readOnly", networkAccess=False),
            isolatedDynamicTools=True,
            instructionSources=[],
        )
        self.item = dict(
            type="agentMessage", phase="final_answer", text='{"answer":"pulse"}', id="reply"
        )
        self.binding = dict(threadId="thread", turnId="turn", sessionId="session")
        self.terminal = dict(
            threadId="thread", turn=dict(id="turn", status="completed", durationMs=23)
        )
        self.begin = dict(turn=dict(id="turn", status="inProgress"))
        self.extra = []
        self.calls = []

    @contextmanager
    def open(self, argv, cwd, env, timeout):
        assert 'model_reasoning_effort="medium"' in argv
        yield self

    def call(self, method, params, **kwargs):
        self.calls.append((method, params))
        if method == "thread/start":
            assert params["isolatedDynamicTools"] and not params["allowProviderModelFallback"]
            return self.started
        assert method == "turn/start" and params["threadId"] == "thread"
        assert params["input"] == [{"type": "text", "text": "What was heard?"}]
        self.stream = iter(
            [
                ("item/completed", dict(self.binding, item=self.item)),
                *self.extra,
                ("turn/completed", self.terminal),
            ]
        )
        return self.begin

    def check(self):
        pass

    def read(self):
        return next(self.stream)

    def event(self, message):
        return message


@pytest.fixture
def transcript(monkeypatch):
    replay = Transcript()
    monkeypatch.setattr(codex, "_app_server", replay.open)
    return replay


def complete():
    return codex.CodexProvider(executable="/bin/echo").complete(provider_request("codex"))


def test_text_success_after_matching_completion(transcript):
    result = complete()
    assert result.status == "ok" and result.parsed == {"answer": "pulse"}
    assert result.model_id == "model-a" and result.latency_ms == 23


@pytest.mark.parametrize(
    "case",
    [
        "interrupted",
        "failed",
        "empty",
        "unknown",
        "stop_reason",
        "missing_thread",
        "wrong_turn",
        "wrong_item",
        "wrong_session",
        "changed_model",
        "changed_provider",
        "effort",
        "reroute",
        "partial",
        "tool_start",
        "tool_in_turn",
        "settings",
        "provider_error",
        "ambiguous",
        "duplicate",
        "bad_json",
        "error_with_text",
        "prior_turn",
        "start_failed",
        "wrong_start",
        "unexpected_model",
    ],
)
def test_interrupted_or_unattributed_text_always_withheld(transcript, case):
    t = transcript
    terminal = t.terminal["turn"]
    if case in ("interrupted", "failed", "empty", "unknown"):
        terminal["status"] = "" if case == "empty" else case
    elif case == "stop_reason":
        terminal["stopReason"] = "max_tokens"
    elif case == "missing_thread":
        t.terminal.pop("threadId")
    elif case == "wrong_turn":
        terminal["id"] = "unrelated"
    elif case == "wrong_item":
        t.binding["turnId"] = "unrelated"
    elif case == "wrong_session":
        t.binding["sessionId"] = "unexpected"
    elif case == "changed_model":
        t.started["model"] = "other"
    elif case == "changed_provider":
        t.thread["modelProvider"] = "other"
    elif case == "effort":
        t.thread["reasoningEffort"] = "high"
    elif case == "reroute":
        t.extra.append(("model/rerouted", dict(t.binding, fromModel="model-a", toModel="other")))
    elif case == "partial":
        t.item["phase"] = "partial_answer"
    elif case == "tool_start":
        t.extra.append(("item/started", dict(t.binding, item=dict(type="commandExecution"))))
    elif case == "tool_in_turn":
        terminal["items"] = [dict(type="fileChange")]
    elif case == "settings":
        t.extra.append(
            (
                "thread/settings/updated",
                dict(t.binding, threadSettings=dict(t.target, model="other")),
            )
        )
    elif case == "provider_error":
        t.extra.append(("error", dict(t.binding, error=dict(message="secret echo"))))
    elif case == "ambiguous":
        terminal["items"] = [dict(t.item, id="other")]
    elif case == "duplicate":
        t.item["text"] = '{"answer":"secret echo","answer":"x"}'
    elif case == "bad_json":
        t.item["text"] = json.dumps({"wrong": "secret echo"})
    elif case == "error_with_text":
        terminal["error"] = {"message": "secret echo"}
    elif case == "prior_turn":
        t.thread["turns"] = [{"id": "yesterday"}]
    elif case == "start_failed":
        t.begin["turn"]["status"] = "interrupted"
    elif case == "wrong_start":
        t.begin["threadId"] = "unexpected"
    elif case == "unexpected_model":
        terminal["model"] = "other"
    result = complete()
    assert result.status == "error" and not result.content and result.parsed is None
    assert "secret echo" not in str(result.error)


def test_explicit_target_drift_and_bad_effort_rejected_at_provider_boundary():
    def execute(**_):
        return dict(content='{"answer":"wrong"}', model_id="substitute")

    provider = codex.CodexProvider(executable="/bin/echo", turn_executor=execute)
    request = provider_request("codex")
    assert provider.complete(request).status == "error"
    request.metadata["reasoning_effort"] = "guess"
    assert provider.complete(request).status == "error"


def test_early_terminal_cannot_hide_buffered_tool_activity(transcript):
    original = transcript.call

    def queued(method, params, **kwargs):
        result = original(method, params, **kwargs)
        if method == "turn/start":
            for event in transcript.stream:
                kwargs["on_event"](*event)
            kwargs["on_event"]("model/rerouted", dict(transcript.binding, toModel="other"))
        return result

    transcript.call = queued
    result = complete()
    assert result.status == "error" and not result.content
