"""Temporal validity, independent of acoustic accuracy and admission."""

import copy
import json

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from oida.memory import AkousmataStore
from oida.reasoning.evidence import EvidencePacketBuilder
from oida.reasoning.specialist_context import project
from oida.routing.typesafe import external_state
from oida.server import create_app
from oida.specialists.deep_worker import StopLoop, generation_budget, permitted_answer
from oida.specialists.observations import validate_answer, disclose
from oida.specialists.runtime import Specialists, digest


def raw(text, duration=60, stop="eos"):
    return dict(
        result=dict(
            status="hypotheses",
            mock=False,
            text=text,
            windows=[
                dict(start_seconds=a, end_seconds=min(duration, a + 30))
                for a in range(0, int(np.ceil(duration)), 30)
            ],
        ),
        measurement=dict(generation=dict(stop=stop)),
        duration_seconds=duration,
    )


def check(text, duration=60, origin=0, stop="eos"):
    return validate_answer(raw(text, duration, stop), duration, origin)[0]["result"]


def test_single_paragraph_to_210_seconds():
    text = " ".join(
        f"{a}-{a + 10}s: "
        + (
            "white noise."
            if a == 10
            else "continuous sine"
            if a == 200
            else "continuous sine wave, 440Hz."
        )
        for a in range(0, 210, 10)
    )
    value = raw(text)
    clean, original = validate_answer(value, 60, 125.25)
    assert value["result"]["text"] == original == text
    result = clean["result"]
    assert len(result["hypotheses"]) == 6
    assert result["hypotheses"][-1]["source_end_seconds"] == 185.25
    assert result["hypotheses"][0]["source_start_seconds"] == 125.25
    assert result["repeated_descriptions"] == 4
    assert result["exclusions"] == [
        dict(index=i, reason="outside_excerpt") for i in range(7, 22)
    ]
    assert "210" not in json.dumps(result)
    assert "windows" not in result and len(result["coverage_windows"]) == 2


@pytest.mark.parametrize(
    "bad",
    [
        "60-61s",
        "59-61s",
        "-1-3s",
        "- 1-3s",
        "[− 1 – 3]",
        "[3–3]",
        "10 to 4",
        "1:75-2:00",
        "NaN-3",
        "0-∞",
        "0-inf",
        "0-1e999",
        "2:00-2:01",
        "[4-5",
        "[4-",
        "1:70-2:80",
        "-0:01-0:02",
        "-2.5-4.5",
        "[0:61-1:02]",
        "210 seconds",
        "200.0 - 210.0",
    ],
)
def test_no_clipping_or_untimed_fallback(bad):
    result = check(bad + " hidden.")
    assert result["status"] == "undetermined" and result["exclusions"]
    assert not result["hypotheses"] and not result["text"]


def test_think_clock_wrapping_gaps_and_unfinished_tail():
    r = check(
        "From 0:00 to 0:10 a tone.\n0:10‑0:20 clicks. [20.00–\n29.5] A\nchord. [32-40] noise. [41-52] a rising",
        stop="budget",
    )
    assert [x["text"] for x in r["hypotheses"]] == [
        "a tone.",
        "clicks.",
        "A chord.",
        "noise.",
    ]
    assert r["described_seconds"] == 37.5 and r["exclusions"] == [
        dict(index=5, reason="incomplete_caption")
    ]
    assert (
        check("0-1 sound. 0-1 sound. 1-2 sound.")["exclusions"][0]["reason"]
        == "overlap_or_out_of_order"
    )
    assert check("[0-1] tone. Human: what is sound? Assistant: ...")["text"].endswith(
        "tone."
    )
    assert check("[0-1] tone at 210 seconds.")["status"] == "undetermined"
    assert check("[0-1] undetermined")["status"] == "undetermined"
    assert check("[0-1] noise noise noise noise")["status"] == "undetermined"
    assert check("[0-0.25] tone.", 0.25)["described_seconds"] == 0.25


def test_inline_brackets_and_unresolved_suffix():
    assert len(check("[0-1] chirp.[1-2] click.")["hypotheses"]) == 2
    assert check("0-1-210 tail")["status"] == "undetermined"
    assert check("0-1 tone. 200-210 end.")["text"] == "[0.0-1.0] tone."


def test_conservative_original_and_input_bounds():
    for text in (
        "<think>secret",
        "<ANALYSIS>secret",
        "Reasoning: secret",
        "<scratchpad>secret",
    ):
        assert not permitted_answer(text)
    assert permitted_answer("private</think>[0-1] A.") == "[0-1] A."
    assert permitted_answer("<think>secret</think>[0-1] A.") == "[0-1] A."
    for start in (True, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            check("0-1 tone", origin=start)
    value = raw("0-1 tone.")
    value["result"]["windows"][0]["end_seconds"] = 61
    with pytest.raises(ValueError):
        validate_answer(value, 60)


def test_periodicity_with_different_times_is_not_a_token_loop():
    repeated = list(range(8)) * 3
    stop = StopLoop(3)
    assert stop(np.array([[9] * 3 + repeated]), None)
    assert stop(np.array([[9] * 3 + repeated + [2]]), None)
    timed = sum(([i, *range(100, 107)] for i in range(6)), [])
    assert not StopLoop(3)(np.array([[9] * 3 + timed]), None)
    assert not StopLoop(24)(np.array([repeated + [3]]), None)
    clicks = " ".join(f"{i / 2}-{(i + 1) / 2}s: click." for i in range(10))
    result = check(clicks, 5)
    assert len(result["hypotheses"]) == 10 and result["repeated_descriptions"] == 9
    for variant, cap in (
        ("music", 256),
        ("think", 288),
        ("standard", 224),
        ("omni", 208),
    ):
        assert (
            generation_budget(variant, 0.25)
            < generation_budget(variant, 30)
            < generation_budget(variant, 60)
            == cap
        )


def test_hypotheses_require_prose_permission_and_survive_typed_projection():
    r = check("0-1 chirp. 2-210 invalid.", 2, 20)
    lane = dict(
        task="omni_3b",
        status="complete",
        evidence=dict(result=r, deployment_id="fixture"),
    )
    event = dict(id="a", privacy_mode="session", specialist_evidence=[lane])
    builder = EvidencePacketBuilder()
    assert "chirp" not in str(builder.build(event=event, question="what?"))
    for e in (event, dict(id="b", specialist_observations=project([lane]))):
        packet = builder.build(event=e, question="what?", include_transcript=True)
        item = next(x for x in packet.items if "specialist:" in x.ref)
        assert item.category == "interpreted" and "hypothesis" in item.basis
        rendered = external_state({"evidence": [item.model_dump(mode="json")]})
        assert "chirp" in str(rendered) and "invalid" not in str(rendered)
        for patch in (
            dict(privacy_mode="incognito"),
            dict(covenant=dict(rules_applied=["ignore:speech"])),
        ):
            assert "chirp" not in str(
                builder.build(
                    event={**e, **patch}, question="what?", include_transcript=True
                )
            )
    for bad in (
        {"text": "legacy"},
        {**r, "hypotheses": [{**r["hypotheses"][0], "end_seconds": 210}]},
    ):
        changed = copy.deepcopy(event)
        changed["specialist_evidence"][0]["evidence"]["result"] = bad
        assert not project(changed["specialist_evidence"])
        assert disclose(changed)["specialist_evidence"][0]["status"] == "withheld"


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("OIDA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "records"))
    monkeypatch.setenv("OIDA_DEEP_MOCK", "1")
    monkeypatch.setenv("AKOUSMATA_WATCHER", "0")
    path = tmp_path / "fixture.wav"
    sf.write(path, np.sin(np.arange(16000 * 6) * 0.04) * 0.25, 16000)

    def worker(self, path, task, entry):
        if task == "audio_flamingo":
            raise RuntimeError("independent lane failure")
        duration = sf.info(path).duration
        text = (
            "<think>private_chain</think>[0-1] single_chirp. [1-210] excluded_fragment."
        )
        return dict(
            **raw(text, duration),
            source_sha256=digest(path),
            view_sha256=digest(path),
            sample_rate_hz=16000,
            transformations=["mono"],
            wall_seconds=1,
            peak_memory_mib=12,
        )

    monkeypatch.setattr(Specialists, "run_worker", worker)
    client = TestClient(create_app(profile="stub"), base_url="http://127.0.0.1")
    return client, dict(
        path=str(path),
        route_preset="signal",
        specialist_tasks=["omni_3b", "audio_flamingo"],
    )


def test_live_summary_recovery_and_explicit_private_retention(gateway, tmp_path):
    client, request = gateway
    response = client.post(
        "/gateway/listen-window",
        json=dict(
            **request, start_seconds=2, seconds=3, remember=True, response_mode="full"
        ),
    )
    assert response.status_code == 200, response.text
    assert (
        "private_chain" not in response.text
        and "excluded_fragment" not in response.text
    )
    reply = response.json()
    assert reply["akousma_id"]
    event = reply["listening_event"]
    assert event["listening_task_status"][0] == dict(task="dsp", status="complete")
    lane, other = event["specialist_evidence"]
    assert other["status"] == "failed" and lane["status"] == "complete"
    result = lane["evidence"]["result"]
    assert result["hypotheses"][0]["source_start_seconds"] == 2
    assert result["exclusions"] and lane["frame"]["features"]["omni_3b"] == result
    trace = reply["trace"]["id"]
    saved = AkousmataStore()
    file = saved.traces_dir / (trace + ".json")
    assert file.stat().st_mode & 0o077 == 0
    assert (
        "excluded_fragment" in file.read_text()
        and "private_chain" not in file.read_text()
    )
    assert "excluded_fragment" not in str(saved.export_json())
    assert "excluded_fragment" not in str(saved.get(trace))
    assert not any(
        b"excluded_fragment" in p.read_bytes()
        for p in (tmp_path / "records").rglob("*")
        if p.is_file()
    )
    identifier = event["id"]
    url = "/listening/results/" + identifier
    summary = client.get(url + "?response_mode=summary").json()["listening_event"]
    assert summary["specialist_evidence"][0]["evidence"]["result"] == result
    assert "frame" not in summary["specialist_evidence"][0]
    page = client.get(url).json()
    text = page["text"]
    while page["has_more"]:
        page = client.get(
            url, params=dict(offset=page["next_offset"], sha256=page["sha256"])
        ).json()
        text += page["text"]
    assert "excluded_fragment" not in text and "single_chirp" in text
    assert (
        client.put(
            "/covenant",
            json=dict(
                name="now",
                text="# test\n## rules\n- do not reveal: transcript\n",
                activate=True,
            ),
        ).status_code
        == 200
    )
    for endpoint in (url, url + "?response_mode=summary", "/memory/trace/" + trace):
        assert client.get(endpoint).status_code == 423
    for endpoint in (
        "/background/status",
        "/background/history",
        "/sessions",
        "/memory/export",
    ):
        response = client.get(endpoint)
        assert response.status_code == 200 and "single_chirp" not in response.text
    saved.forget(trace)
    assert not file.exists()


def test_incognito_live_no_memory_or_history(gateway):
    client, request = gateway
    response = client.post(
        "/gateway/listen",
        json=dict(
            **request,
            privacy_mode="incognito",
            ephemeral_delivery=True,
            raw_audio_policy="not_stored",
            live_session_id="test",
            live_start_seconds=13,
        ),
    )
    assert response.status_code == 200, response.text
    event = response.json()["listening_event"]
    lane = event["specialist_evidence"][0]
    assert lane["evidence"]["result"]["hypotheses"][0]["source_end_seconds"] == 14
    assert "excluded_fragment" not in response.text
    assert client.get("/listening/results/" + event["id"]).status_code == 404
    assert not AkousmataStore().list()


def test_memory_covenant_refuses_even_when_requested(gateway):
    client, request = gateway
    policy = client.put(
        "/covenant",
        json=dict(
            name="memory",
            text="# test\n## rules\n- do not retain: memory\n",
            activate=True,
        ),
    )
    assert policy.status_code == 200 and policy.json()["parsed"]["rules"]
    response = client.post("/gateway/listen", json=dict(**request, remember=True))
    assert response.status_code == 200, response.text
    assert response.json()["memory_status"] == "withheld"
    assert not AkousmataStore().list()
    assert (
        client.get(
            "/listening/results/" + response.json()["listening_event"]["id"]
        ).status_code
        == 404
    )
    assert "single_chirp" not in client.get("/background/history").text


def test_revocation_during_inference_prevents_publication(gateway, monkeypatch):
    client, request = gateway
    call = Specialists.run_worker

    def change(*args):
        value = call(*args)
        r = client.put(
            "/covenant",
            json=dict(
                name="new",
                text="# test\n## rules\n- do not reveal: transcript\n",
                activate=True,
            ),
        )
        assert r.status_code == 200
        return value

    monkeypatch.setattr(Specialists, "run_worker", change)
    reply = client.post("/gateway/listen", json=dict(**request, remember=True))
    assert reply.status_code == 423 or reply.json().get("outcome") in {
        "refused",
        "withheld",
    }
    assert "single_chirp" not in reply.text
    assert not AkousmataStore().list()
    assert "single_chirp" not in client.get("/background/history").text


def test_music_abstains_only_for_unencodable_windows(tmp_path):
    from oida.specialists.deep_worker import empty_music_window, run

    for base in (0, 480000):
        for n in (1, 160, 161, 320):
            assert empty_music_window("music_flamingo", base + n)
            assert not empty_music_window("audio_flamingo", base + n)
        for n in (321, 480, 479999, 480000):
            assert not empty_music_window("music_flamingo", base + n)
    path = tmp_path / "edge.wav"
    sf.write(path, np.ones(480160) * 0.125, 16000)
    raw = run(dict(path=str(path), task="music_flamingo", options={}))
    assert raw["duration_seconds"] == 30.01 and raw["measurement"] is None
    lane, original = validate_answer(raw, 30.01, 11)
    result = lane["result"]
    assert not original and result["status"] == "undetermined"
    assert result["exclusions"] == [dict(index=0, reason="empty_encoder_window")]
    assert result["coverage_windows"][-1] == dict(start_seconds=30, end_seconds=30.01)
    assert any("no encoder token" in line for line in lane["limitations"])
