"""Local synthetic peer. No accounts, owner, network, recordings or DAW required."""

import base64
import collections
import json
import os
from pathlib import Path
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import traceback
import time

lock = threading.Lock()
ready = threading.Event()
tickets = {}
group = {}
counts = collections.Counter()
errors = []
agent = "agent-" + "a" * 64 + "-high"
permissions = {"allow_external_audio", "allow_external_text", "allow_speech"}
external_prepares = []


def check_audio(req, job):
    assert set(req["audio"]) == set(job["buses"]) == set(job["channels"])
    assert req["ticket"] == "ticket-" + req["operation_id"]
    first = req.get("start_sample", 0)
    assert isinstance(req["epoch"], int)
    for name, data in req["audio"].items():
        width = job["channels"][name]
        raw = base64.b64decode(data, validate=True)
        assert len(raw) == 48000 * width * 4
        question = job.get("focus_question")
        for i, frame in enumerate(struct.iter_unpack("<" + "f" * width, raw), first):
            x = -0.0 if i % 97 == 0 else (i % 127) / 128
            y = 0.75 if i % 191 == 11 else -0.25
            value = x if (name == "A") != (question == "swapped") else y
            expected = (value, -value)[:width]
            if question == "silent":
                assert name == "B"
                expected = (0.0,) * width
            assert frame == expected, (name, i, frame, expected)


def handle(req):
    op, instance, operation = req["op"], req["instance_id"], req["operation_id"]
    assert req["v"] == 1 and instance and operation
    assert "alias" not in req and "alias_b" not in req and "track" not in req
    if op != "prepare":
        assert permissions.isdisjoint(req)
    with lock:
        counts[op] += 1
    session = "session-" + instance
    if op == "discover":
        assert req.get("session", session) == session
        return dict(
            ok=True,
            session=session,
            presets=[dict(id="basic", name="General")],
            identity_active=True,
            identity_sha256="a" * 64,
            identity_url="http://127.0.0.1:9000/#settings-listening",
            model_id="fixture",
            models=[
                dict(id="fixture", name="Fixture", state="resident"),
                dict(id="remote", name="Remote", remote=True),
                dict(
                    id=agent,
                    name="codex · fixture · high",
                    qualified=True,
                    provider="codex",
                    remote=True,
                    local=False,
                ),
                dict(
                    id=agent + "2",
                    name="Invalid",
                    qualified=False,
                    provider="codex",
                    remote=True,
                    local=False,
                ),
            ],
            modes=["general"],
        )
    assert req["session"] == session
    if op == "warm":
        assert req["audio_model"] == "fixture"
        return dict(ok=True)
    if op == "prepare":
        assert req["consent_granted"] is True and req["sample_rate"] == 48000
        assert req["seconds"] == 1 and req["route_preset"] == "basic"
        if req.get("audio_model") == agent:
            assert req["allow_external_audio"] is True and req["allow_speech"] is True
            assert len(req["buses"]) == 1 and "group_id" not in req
            if req.get("allow_external_text") is True:
                assert req["focus_question"] == "Share this focus"
            else:
                assert "allow_external_text" not in req and "focus_question" not in req
            external_prepares.append(bool(req.get("allow_external_text")))
        else:
            assert req.get("audio_model", "fixture") == "fixture"
            assert permissions.isdisjoint(req)
        if req.get("focus_question") == "refused":
            return dict(ok=False, error="Withheld by fixture")
        if req.get("focus_question") == "malformed":
            return dict(ok="true", ticket="bad-ticket")
        assert operation not in tickets
        tickets[operation] = req
        return dict(ok=True, ticket="ticket-" + operation)
    if op == "cancel":
        tickets.pop(operation, None)
        return dict(ok=True)
    assert op == "listen"
    job = tickets.pop(operation)
    assert job["instance_id"] == instance
    check_audio(req, job)
    if job.get("focus_question") == "slow":
        time.sleep(0.15)
        return dict(ok=True, reading="Expired answer")
    if "group_id" in job:
        assert req["start_sample"] == job["start_sample"] == 1093
        assert job["group_size"] == 3 and job["group_id"] == "fixture-project-01"
        with lock:
            group[job["group_slot"]] = instance
            if set(group) == {1, 2, 3} and len(set(group.values())) == 3:
                ready.set()
        assert ready.wait(3)
    reply = dict(
        ok=True,
        outcome="listened",
        retention_allowed=False,
        epoch=req["epoch"],
        start_sample=req.get("start_sample"),
        model_id="fixture",
        evidence="Native samples checked",
        reading="Synthetic reading",
    )
    if job.get("focus_question") == "incomplete":
        del reply["retention_allowed"]
        reply["reading"] = "Unconfirmed answer"
    return reply


class Peer(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            req = json.loads(self.rfile.readline(2_000_000))
            reply = handle(req)
            reply.update(
                v=1, operation_id=req["operation_id"], instance_id=req["instance_id"]
            )
            try:
                self.wfile.write(json.dumps(reply).encode() + b"\n")
            except BrokenPipeError:
                assert reply.get("reading") == "Expired answer"
        except Exception:
            errors.append(traceback.format_exc())
            traceback.print_exc()


# Unix socket paths are shorter than many CI checkout and build paths.
with tempfile.TemporaryDirectory(dir="/tmp") as folder:
    path = str(Path(folder) / "peer")
    with socketserver.ThreadingUnixStreamServer(path, Peer) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            subprocess.run(
                sys.argv[1:],
                env=dict(os.environ, OIDA_DAW_SOCKET=path, OIDA_DAW_FIXTURE="1"),
                check=True,
                timeout=45,
            )
        finally:
            server.shutdown()
            worker.join()
    assert not errors, errors
    ui = int(sys.platform == "darwin")
    assert external_prepares == [False] * (1 + ui) + [True], external_prepares
    assert ready.is_set() and counts["listen"] == 14 + ui and counts["cancel"] >= 5, (
        counts
    )
    assert not tickets, list(tickets)
    print("Validated local requests", dict(counts))
