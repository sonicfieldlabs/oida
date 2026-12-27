"""Single, correlated Antigravity ACP session. No client tools or prompts on discovery."""

from __future__ import annotations

import base64
import json
import time
from uuid import UUID

from .contracts import MODELS, VERSIONS, Refusal, Stopped, obj, require
from .protocol import Deadline, usage

MODEL = MODELS["antigravity"]


def _index(rows, key):
    require(isinstance(rows, list) and 0 < len(rows) <= 256, "invalid_options")
    index = {}
    for row in rows:
        value = obj(row).get(key)
        require(isinstance(value, str) and value and value not in index, "ambiguous_options")
        index[value] = row
    return index


def _selection(data):
    options = _index(data.get("configOptions"), "id")
    values, choices = {}, {}
    for key in ("mode", "model", "thought_level"):
        row = obj(options.get(key))
        choices[key] = _index(row.get("options"), "value")
        value = row.get("currentValue")
        require(
            row.get("type") == "select" and isinstance(value, str) and value in choices[key],
            "unconfirmed_selection",
        )
        values[key] = value
    require(values["mode"] == "default", "permission_mode_changed")
    if "models" in data:
        require(
            obj(data["models"]).get("currentModelId")
            == f"{values['model']}-{values['thought_level']}",
            "conflicting_acp_model",
        )
    return values["model"], values["thought_level"], choices


class Session:
    def __init__(self, wire):
        self.wire = wire
        self.session_id = None

    def discover(self, cwd, settings, revision):
        response = self.wire.call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "oida", "version": "1"},
            },
        )
        caps = obj(response.get("agentCapabilities"))
        info = obj(response.get("agentInfo"))
        sessions = obj(caps.get("sessionCapabilities"))
        require(
            type(response.get("protocolVersion")) is int
            and response["protocolVersion"] == 1
            and info.get("version") == VERSIONS["antigravity"]
            and info.get("name") == "Antigravity ACP Server"
            and obj(caps.get("promptCapabilities")).get("audio") is True
            and all(isinstance(sessions.get(action), dict) for action in ("list", "close")),
            "unverified_acp",
        )
        existing = self.wire.call("session/list", {})
        require(
            existing.get("sessions") == [] and existing.get("nextCursor") is None, "reused_session"
        )
        data = self.wire.call("session/new", {"cwd": str(cwd), "mcpServers": []})
        sid = data.get("sessionId")
        require(isinstance(sid, str) and str(UUID(sid)) == sid, "invalid_session")
        self.session_id = sid
        tier = obj(obj(obj(data.get("_meta")).get("antigravity")).get("tier"))
        require(
            tier.get("name") in ("Google AI Plus", "Google AI Pro", "Google AI Ultra")
            and isinstance(tier.get("id"), str)
            and tier["id"],
            "subscription_required",
        )
        deployment = settings.deployment("antigravity", revision, tier["id"], tier["name"])
        self.active, effort, choices = _selection(data)
        catalog = obj(data.get("models"))
        variants = _index(catalog.get("availableModels"), "modelId")
        current = catalog.get("currentModelId")
        require(
            current == f"{self.active}-{effort}" and current in variants, "conflicting_acp_model"
        )
        return [
            dict(harness="antigravity", model_id=MODEL, deployment_id=deployment, effort=level)
            for level in ("none", "low", "medium", "high", "xhigh", "max")
            if MODEL in choices["model"]
            and f"{MODEL}-{level}" in variants
            and (self.active != MODEL or level in choices["thought_level"])
        ]

    def call(self, method, params, observe, submit=None):
        def update(name, data):
            require(
                name == "session/update" and data.get("sessionId") == self.session_id,
                "unrelated_acp_event",
            )
            event = obj(data.get("update"))
            require(
                event.get("sessionId", self.session_id) == self.session_id, "unrelated_acp_event"
            )
            kind = event.get("sessionUpdate")
            if kind == "available_commands_update":
                return
            if method != "session/prompt" and kind == "usage_update":
                return
            observe(event)

        response = self.wire.call(
            method, dict(sessionId=self.session_id, **params), on_event=update, submit=submit
        )
        require(
            response.get("sessionId", self.session_id) == self.session_id, "unrelated_acp_event"
        )
        return response

    def select(self, effort):
        def set_option(key, value):
            def confirm(event):
                require(
                    event.get("sessionUpdate") == "config_option_update", "unexpected_acp_event"
                )
                active, level, _ = _selection(event)
                require(
                    active == MODEL and (key == "model" or level == effort), "acp_target_changed"
                )

            result = self.call(
                "session/set_config_option", {"configId": key, "value": value}, confirm
            )
            return _selection(result)

        if self.active != MODEL:
            active, _, choices = set_option("model", MODEL)
            require(active == MODEL and effort in choices["thought_level"], "acp_model_unavailable")
        require(
            set_option("thought_level", effort)[:2] == (MODEL, effort), "unconfirmed_acp_effort"
        )

    def listen(self, request, packet, task, schema, receipt, submit):
        self.select(request.effort)
        receipt.update(
            session_id=self.session_id,
            effective_model=MODEL,
            model_basis="acp_session_config",
            prompt_id=self.wire.serial + 1,
        )
        parts, length = [], 0
        message_id = None

        def observe(event):
            nonlocal length, message_id
            kind = event.get("sessionUpdate")
            if kind == "agent_message_chunk":
                payload = obj(event.get("content"))
                chunk = payload.get("text")
                require(
                    payload.get("type") == "text" and isinstance(chunk, str), "nontext_acp_chunk"
                )
                key = event.get("messageId")
                require(key is None or (isinstance(key, str) and key), "invalid_message_id")
                if parts:
                    require(message_id == key, "mixed_acp_messages")
                message_id = key
                length += len(chunk)
                require(length <= 48_000, "excessive_report")
                parts.append(chunk)
            elif kind == "config_option_update":
                require(_selection(event)[:2] == (MODEL, request.effort), "acp_target_changed")
            elif kind == "current_mode_update":
                require(event.get("currentModeId") == "default", "permission_mode_changed")
            elif kind == "usage_update":
                meta = obj(obj(event.get("_meta", {})).get("antigravity", {}))
                counters = usage(meta.get("turnUsage"), acp=True)
                if counters:
                    before = receipt.get("usage")
                    require(
                        not before or counters["totalTokens"] >= before["totalTokens"],
                        "invalid_usage",
                    )
                    receipt["usage"] = counters
            elif kind == "session_info_update":
                require(
                    event.keys() <= {"sessionUpdate", "title", "updatedAt"}, "unexpected_acp_event"
                )
            elif kind != "agent_thought_chunk":
                raise Refusal("unexpected_acp_activity")

        prompt = [
            {
                "type": "text",
                "text": task
                + "\nRespond with JSON only following this schema: "
                + json.dumps(schema, separators=(",", ":")),
            },
            {
                "type": "audio",
                "mimeType": "audio/wav",
                "data": base64.b64encode(packet.wav).decode(),
            },
        ]
        try:
            result = self.call("session/prompt", {"prompt": prompt}, observe, submit)
        except (Stopped, KeyboardInterrupt):
            receipt["cancellation"] = self.wire.interrupt(
                "session/cancel", {"sessionId": self.session_id}
            )
            raise
        reason = result.get("stopReason")
        require(
            reason in ("end_turn", "cancelled", "refusal", "max_tokens", "max_turn_requests")
            and result.keys() <= {"stopReason", "usage"},
            "invalid_terminal",
        )
        counters = usage(result.get("usage"), acp=True)
        require(
            not counters or not receipt.get("usage") or counters == receipt["usage"],
            "conflicting_usage",
        )
        receipt.update(
            completion=reason, usage=counters or receipt.get("usage"), delivery="accepted"
        )
        require(reason == "end_turn", reason)
        return "".join(parts)

    def close(self):
        if self.session_id:
            try:
                self.wire.check = Deadline(
                    min(time.monotonic() + 1, self.wire.check.end), self.wire.check.cancelled
                )
                self.wire.call("session/close", {"sessionId": self.session_id})
            except (OSError, Refusal):
                pass
