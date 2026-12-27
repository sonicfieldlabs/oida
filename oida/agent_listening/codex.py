"""App Server protocol checks shared by separate audio and text entry points."""

from __future__ import annotations

import base64
import re
from collections import deque

from oida import __version__

from .contracts import MODELS, VERSIONS, Refusal, Stopped, obj, require
from .protocol import usage


def _identifier(value):
    require(
        isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,159}", value),
        "bad_codex_id",
    )
    return value


def initialize(wire, home=None):
    result = wire.call(
        "initialize",
        {
            "clientInfo": {"name": "oida", "title": "Oída", "version": __version__},
            "capabilities": {"experimentalApi": True, "requestAttestation": False},
        },
    )
    if home is not None:
        require(
            result.get("codexHome") == str(home)
            and str(result.get("userAgent")).startswith(f"oida/{VERSIONS['codex']} "),
            "unverified_codex",
        )
    wire.send({"method": "initialized"})


def _passive(method, params):
    require(method == "account/rateLimits/updated", "unexpected_notification")


def model_pages(wire):
    cursor, seen = None, set()
    for _ in range(16):
        page = wire.call(
            "model/list",
            {"cursor": cursor, "includeHidden": False, "limit": 100, "modelProvider": "openai"},
            on_event=_passive,
        )
        rows = page.get("data")
        require(isinstance(rows, list) and len(rows) <= 100, "invalid_catalog")
        for row in rows:
            yield obj(row)
        cursor = page.get("nextCursor")
        if cursor is None:
            return
        require(
            isinstance(cursor, str) and 0 < len(cursor) <= 4096 and cursor not in seen,
            "incomplete_catalog",
        )
        seen.add(cursor)
    raise Refusal("incomplete_catalog")


def discover(wire, cwd, settings, revision):
    initialize(wire, cwd)
    identity = wire.call("account/read", {"refreshToken": False}, on_event=_passive)
    login = obj(identity.get("account"))
    user = identity.get("userId")
    require(
        login.get("type") == "chatgpt"
        and isinstance(user, str)
        and user.strip()
        and login.get("planType") not in ("free", "unknown"),
        "subscription_required",
    )
    deployment = settings.deployment(
        "codex", revision, user, login.get("workspaceName"), login.get("planType")
    )
    candidates = [
        row
        for row in model_pages(wire)
        if row.get("model") == MODELS["codex"] and row.get("hidden") is False
    ]
    if not candidates:
        return []
    require(len(candidates) == 1, "ambiguous_catalog")
    row = candidates[0]
    modalities = row.get("inputModalities")
    if not isinstance(modalities, list) or "audio" not in modalities or "text" not in modalities:
        return []
    options = row.get("supportedReasoningEfforts")
    require(isinstance(options, list) and 0 < len(options) <= 32, "missing_efforts")
    efforts = [obj(option).get("reasoningEffort") for option in options]
    require(
        all(isinstance(e, str) and re.fullmatch("[a-z][a-z0-9_-]{0,31}", e) for e in efforts)
        and len(set(efforts)) == len(efforts)
        and row.get("defaultReasoningEffort") in efforts,
        "invalid_efforts",
    )
    return [
        dict(harness="codex", model_id=MODELS["codex"], effort=e, deployment_id=deployment)
        for e in efforts
    ]


def thread_options():
    return {
        "ephemeral": True,
        "approvalPolicy": "never",
        "sandbox": "read-only",
        "environments": [],
        "isolatedDynamicTools": True,
        "dynamicTools": [],
        "modelProvider": "openai",
        "allowProviderModelFallback": False,
    }


def _target(data, model, effort, *, required=False):
    for key, value in (("model", model), ("modelProvider", "openai"), ("reasoningEffort", effort)):
        if required or key in data:
            require(data.get(key) == value, "changed_codex_target")
    require(
        data.get("effort", effort) == effort and data.get("modelId", model) == model,
        "changed_codex_target",
    )


def _thread(started, model, effort):
    thread = obj(started.get("thread"))
    _target(thread, model, effort, required=True)
    _target(started, model, effort, required=True)
    require(
        thread.get("ephemeral") is True
        and thread.get("turns") == []
        and thread.get("environments") == []
        and started.get("isolatedDynamicTools") is True
        and started.get("instructionSources") == []
        and started.get("approvalPolicy") == "never"
        and started.get("sandbox") == {"type": "readOnly", "networkAccess": False}
        and not any(
            thread.get(key)
            for key in ("parentThreadId", "forkedFromId", "path", "projectId", "attachedToThreadId")
        )
        and not started.get("dynamicTools")
        and not thread.get("dynamicTools"),
        "unconfirmed_isolation",
    )
    return _identifier(thread.get("id"))


class Turn:
    def __init__(self, started, model, effort, receipt):
        self.model = _identifier(model)
        require(self.model not in ("auto", "default"), "unconfirmed_model")
        self.effort = effort
        self.thread = _thread(started, model, effort)
        self.session = started.get("sessionId", started["thread"].get("sessionId"))
        if self.session is not None:
            _identifier(self.session)
        self.turn = None
        self.answer = None
        self.receipt = receipt
        self.binding(started)
        self.binding(started["thread"])
        receipt.update(
            thread_id=self.thread, effective_model=model, model_basis="app_server_thread"
        )

    def binding(self, data):
        require(
            data.get("threadId", self.thread) == self.thread
            and data.get("turnId", self.turn) == self.turn
            and data.get("sessionId", self.session) == self.session,
            "unrelated_codex_event",
        )
        _target(data, self.model, self.effort)

    def item(self, item, complete):
        kind = obj(item).get("type")
        self.binding(item)
        require(kind in ("userMessage", "reasoning", "agentMessage"), "tool_activity")
        if (
            kind != "agentMessage"
            or not complete
            or item.get("phase") in ("commentary", "partial_answer")
        ):
            return
        candidate = (_identifier(item.get("id")), item.get("text"))
        require(
            item.get("phase") in (None, "final_answer")
            and not item.get("memoryCitation")
            and isinstance(candidate[1], str)
            and candidate[1].strip()
            and (self.answer is None or self.answer == candidate),
            "invalid_final_answer",
        )
        self.answer = candidate

    def turn_data(self, data):
        self.binding(data)
        turn = obj(data.get("turn"))
        self.binding(turn)
        require(turn.get("id") == self.turn, "wrong_turn")
        require(turn.get("error") is None, "provider_error")
        for reason in ("finishReason", "stopReason"):
            if reason in turn:
                require(turn[reason] in ("completed", "end_turn", "stop"), "invalid_terminal")
        items = turn.get("items", [])
        require(isinstance(items, list))
        for item in items:
            self.item(item, turn.get("status") == "completed")
        return turn

    def observe(self, method, params):
        self.binding(params)
        if method == "model/rerouted":
            self.receipt.update(rerouted=True, effective_model=None)
            raise Refusal("rerouted")
        if method == "thread/started":
            thread = obj(params.get("thread"))
            require(thread.get("id") == self.thread and not thread.get("turns"), "wrong_thread")
            self.binding(thread)
        elif method == "thread/settings/updated":
            require(params.get("threadId") == self.thread, "wrong_thread")
            settings = obj(params.get("threadSettings"))
            self.binding(settings)
            _target(settings, self.model, self.effort, required=True)
        elif method in ("thread/status/changed", "thread/name/updated"):
            require(params.get("threadId") == self.thread, "wrong_thread")
        elif method == "account/rateLimits/updated":
            return
        elif method in ("turn/started", "turn/completed"):
            require(self.turn and params.get("threadId") == self.thread, "wrong_thread")
            turn = self.turn_data(params)
            if method == "turn/started":
                require(turn.get("status") == "inProgress", "invalid_turn_start")
                return
            status = turn.get("status")
            require(status in ("completed", "interrupted", "failed"), "invalid_terminal")
            self.receipt["completion"] = status
            require(status == "completed", status)
            require(self.answer is not None, "missing_final_answer")
            return self.answer[1], turn.get("durationMs")
        else:
            require(
                self.turn
                and params.get("threadId") == self.thread
                and params.get("turnId") == self.turn,
                "unrelated_codex_event",
            )
            if method in ("item/started", "item/completed"):
                self.item(params.get("item"), method == "item/completed")
            elif method == "thread/tokenUsage/updated":
                counters = usage(obj(params.get("tokenUsage")).get("total"))
                prior = self.receipt.get("usage")
                require(
                    counters and (not prior or counters["totalTokens"] >= prior["totalTokens"]),
                    "invalid_usage",
                )
                self.receipt["usage"] = counters
            elif method not in (
                "item/agentMessage/delta",
                "item/reasoning/summaryTextDelta",
                "item/reasoning/summaryPartAdded",
                "item/reasoning/textDelta",
            ):
                raise Refusal("unexpected_codex_activity")


def execute(wire, thread_params, turn_params, receipt, submit=None):
    pending = deque()

    def queue(method, params):
        pending.append((method, params))

    started = wire.call("thread/start", thread_params, on_event=queue)
    model = thread_params.get("model", started.get("model"))
    state = Turn(started, model, turn_params["effort"], receipt)
    while pending:
        state.observe(*pending.popleft())
    response = wire.call(
        "turn/start", {**turn_params, "threadId": state.thread}, submit=submit, on_event=queue
    )
    state.turn = _identifier(obj(response.get("turn")).get("id"))
    require(state.turn_data(response).get("status") == "inProgress", "invalid_turn_start")
    receipt.update(turn_id=state.turn, delivery="accepted")
    try:
        while True:
            wire.check()
            event = pending.popleft() if pending else wire.event(wire.read())
            if result := state.observe(*event):
                # A terminal event buffered before the turn/start reply cannot
                # conceal a subsequent tool request, reroute or second result.
                require(not pending, "ambiguous_codex_terminal")
                return result
    except (Stopped, KeyboardInterrupt):
        receipt["cancellation"] = wire.interrupt(
            "turn/interrupt", {"threadId": state.thread, "turnId": state.turn}
        )
        raise


def listen(wire, request, packet, task, schema, receipt, submit):
    thread = dict(
        thread_options(),
        model=request.model_id,
        baseInstructions="Interpret the supplied signal only. Never use tools.",
        developerInstructions="Return only the requested structured response.",
    )
    turn = {
        "model": request.model_id,
        "effort": request.effort,
        "approvalPolicy": "never",
        "outputSchema": schema,
        "input": [
            {"type": "text", "text": task},
            {
                "type": "audio",
                "url": "data:audio/wav;base64," + base64.b64encode(packet.wav).decode(),
            },
        ],
    }
    return execute(wire, thread, turn, receipt, submit)[0]
