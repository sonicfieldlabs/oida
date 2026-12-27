"""Bounded, single-request stdio used by App Server and ACP."""

from __future__ import annotations

import json
import os
import selectors
import time
from collections.abc import Callable
from dataclasses import dataclass

from .contracts import Refusal, Stopped, decode, obj, require


@dataclass(frozen=True)
class Deadline:
    end: float
    cancelled: Callable[[], bool]

    def __call__(self):
        if time.monotonic() >= self.end:
            raise Stopped("timeout")
        if self.cancelled():
            raise Stopped("cancelled")


class Wire:
    def __init__(self, process, check: Deadline, *, acp=False, audio=True):
        self.reader, self.writer = process.stdout.fileno(), process.stdin.fileno()
        for fd in (self.reader, self.writer):
            os.set_blocking(fd, False)
        self.check = check
        self.acp = acp
        self.max_input = (16 if audio else 2) * 1024**2
        self.remaining = ((52 if not acp else 5) if audio else 8) * 1024**2
        self.buffer = bytearray()
        self.serial = self.lines = 0

    def wait(self, fd, event):
        with selectors.DefaultSelector() as poll:
            poll.register(fd, event)
            while True:
                self.check()
                if poll.select(0.05):
                    self.check()
                    return

    def send(self, message: dict, submit=None):
        if self.acp:
            message = {"jsonrpc": "2.0", **message}
        data = memoryview(
            json.dumps(message, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        )
        require(len(data) <= self.max_input, "packet_too_large")
        while data:
            self.wait(self.writer, selectors.EVENT_WRITE)
            if submit is not None:
                submit()
                submit = None
            written = os.write(self.writer, data[:65536])
            require(written > 0, "closed_pipe")
            data = data[written:]

    def read(self):
        self.check()
        self.lines += 1
        require(self.lines <= 8192, "too_many_events")
        pos = 0
        while (end := self.buffer.find(b"\n", pos)) < 0:
            self.wait(self.reader, selectors.EVENT_READ)
            chunk = os.read(self.reader, 65536)
            self.remaining -= len(chunk)
            require(chunk and self.remaining >= 0, "incomplete_or_excessive_stream")
            pos = len(self.buffer)
            self.buffer.extend(chunk)
        raw = bytes(self.buffer[:end])
        del self.buffer[: end + 1]
        value = decode(raw)
        if self.acp:
            require(value.get("jsonrpc") == "2.0", "acp_version")
        return value

    @staticmethod
    def event(value):
        require(
            "id" not in value
            and not value.keys() & {"result", "error"}
            and isinstance(value.get("method"), str),
            "server_request",
        )
        return value["method"], obj(value.get("params"))

    def call(self, method, params, *, submit=None, on_event=None):
        self.serial += 1
        self.send({"method": method, "id": self.serial, "params": params}, submit)
        while True:
            value = self.read()
            if "method" in value:
                event = self.event(value)
                require(on_event is not None, "unexpected_notification")
                on_event(*event)
                continue
            require(type(value.get("id")) is int and value["id"] == self.serial, "wrong_rpc_id")
            require("error" not in value, "provider_error")
            return obj(value.get("result"))

    def interrupt(self, method, params):
        self.check = Deadline(time.monotonic() + 0.5, lambda: False)
        state = "unconfirmed"
        try:
            if self.acp:
                self.send({"method": method, "params": params})
            else:
                self.serial += 1
                self.send({"method": method, "id": self.serial, "params": params})
            state = "requested"
            # Give the worker a bounded chance to process the interrupt before
            # it is reaped. Neither an acknowledgement nor late text settles usage.
            while True:
                value = self.read()
                if "method" in value:
                    self.event(value)
                    continue
                if (
                    type(value.get("id")) is not int
                    or value["id"] != self.serial
                    or "error" in value
                ):
                    break
                result = obj(value.get("result"))
                if not self.acp or result.get("stopReason") == "cancelled":
                    state = "acknowledged"
                break
        except (Refusal, OSError):
            pass
        return state


def usage(raw, *, acp=False):
    if raw is None:
        return None
    keys = {"inputTokens", "outputTokens", "totalTokens"}
    extra = (
        {"thoughtTokens", "cachedReadTokens", "cachedWriteTokens"}
        if acp
        else {
            "reasoningOutputTokens",
            "cachedInputTokens",
        }
    )
    require(keys <= obj(raw).keys(), "invalid_usage")
    counters = {k: raw[k] for k in keys | extra if raw.get(k) is not None}
    require(
        keys <= counters.keys()
        and all(type(v) is int and 0 <= v <= 10**12 for v in counters.values()),
        "invalid_usage",
    )
    require(
        counters["inputTokens"] + counters["outputTokens"] == counters["totalTokens"]
        and counters.get("cachedReadTokens", 0) <= counters["inputTokens"]
        and counters.get("cachedInputTokens", 0) <= counters["inputTokens"]
        and counters.get("thoughtTokens", 0) <= counters["outputTokens"]
        and counters.get("reasoningOutputTokens", 0) <= counters["outputTokens"],
        "invalid_usage",
    )
    return counters
