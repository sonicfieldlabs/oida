from contextlib import closing
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from oida.background import BackgroundRuntime
from oida.server import create_app


def read_event(client, event_id):
    path = "/listening/results/" + event_id
    response = client.get(path)
    response.raise_for_status()
    page = response.json()
    digest = page["sha256"]
    text = page["text"]
    while page["has_more"]:
        page = client.get(
            path, params={"offset": page["next_offset"], "sha256": digest}
        ).json()
        text += page["text"]
    assert hashlib.sha256(text.encode()).hexdigest() == digest
    return json.loads(text), digest


@pytest.mark.parametrize("partial", [False, True])
def test_last_window_links_survive_restart(tmp_path, monkeypatch, partial):
    monkeypatch.setenv("OIDA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "store"))
    if partial:

        def fail(record):
            raise OSError("shared store unavailable")

        monkeypatch.setattr("oida.akousma_bridge.persist_akousma", fail)
    source = tmp_path / "source.wav"
    sf.write(source, np.full(32000, 0.1), 16000)
    expected = {}
    with closing(
        TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
    ) as client:
        for start in (0, 1):
            reply = client.post(
                "/gateway/listen-window",
                json=dict(
                    path=str(source),
                    start_seconds=start,
                    seconds=1,
                    remember=True,
                    route_preset="signal",
                    response_mode="full",
                ),
            )
            assert reply.status_code == 200, reply.text
            event = reply.json()["listening_event"]
            assert event["memory"]["saved_trace_id"]
            assert bool(event["memory"].get("akousma_id")) == (not partial)
            expected[event["id"]] = read_event(client, event["id"])
            assert expected[event["id"]][0]["memory"] == event["memory"]
    with closing(
        TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
    ) as client:
        for identifier, prior in expected.items():
            assert read_event(client, identifier) == prior
        client.put(
            "/covenant",
            json=dict(
                name="restricted",
                text="# Test\n## rules\n- do not reveal: transcript\n",
                activate=True,
            ),
        ).raise_for_status()
        for identifier, (_, digest) in expected.items():
            assert (
                client.get(
                    "/listening/results/" + identifier,
                    params={"sha256": digest, "offset": 1},
                ).status_code
                == 423
            )


def test_out_of_order_links_do_not_republish_events(tmp_path):
    runtime = BackgroundRuntime(config_path=tmp_path / "config.json")
    for i in range(3):
        runtime.finish_action({"id": str(i), "memory": {"notes": ["kept"]}})
    runtime.state.recent_events.pop()

    def finish(i):
        runtime.record_memory_links(
            str(i), trace_id=f"trace_{i}", akousma_id=f"akm_{i}", human_akousma_id=None
        )

    with ThreadPoolExecutor(3) as pool:
        list(pool.map(finish, (2, 0, 1)))
    restored = BackgroundRuntime(config_path=tmp_path / "config.json")
    assert [e["id"] for e in restored.state.recent_events] == ["2", "1"]
    for e in restored.state.recent_events:
        assert e["memory"] == dict(
            notes=["kept"],
            saved_trace_id="trace_" + e["id"],
            akousma_id="akm_" + e["id"],
        )


@pytest.mark.parametrize("reason", ["incognito", "policy", "disabled", "private_event"])
def test_denied_completion_never_persists_links(tmp_path, reason):
    runtime = BackgroundRuntime(config_path=tmp_path / "background.json")
    runtime.finish_action(
        {
            "id": "one",
            "privacy_mode": "incognito" if reason == "private_event" else "session",
        }
    )
    if reason == "incognito":
        runtime.config.incognito = True
    if reason == "policy":
        runtime.current_policy = lambda: SimpleNamespace(
            forbids_retention=lambda _: True
        )
    if reason == "disabled":
        runtime.config.recent_history["enabled"] = False
    runtime.record_memory_links(
        "one", trace_id="trace_private", akousma_id="akm_private", human_akousma_id=None
    )
    assert (
        not runtime.history_path.exists()
        or "_private" not in runtime.history_path.read_text()
    )
