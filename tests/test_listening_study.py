import io
import json
import socket
import wave
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from unittest.mock import patch
from uuid import UUID

import pytest

from scripts import listening_study as study


@pytest.fixture(scope="module")
def packet():
    return study.make_packet("private-local-seed")


def test_seed_replays_with_opaque_names_and_separate_key(packet):
    again = study.make_packet(packet.key["seed"])
    assert packet == again
    other = study.make_packet("different-seed")
    assert packet.trials != other.trials
    assert packet.audio.keys().isdisjoint(other.audio)
    assert Counter(packet.audio.values()) == Counter(other.audio.values())
    assert len(packet.audio) == 53
    assert len(packet.trials) == len(packet.key["answers"]) == 41
    assert all(UUID(hex=uid).version == 4 for uid in [*packet.audio, *packet.key["answers"]])
    manifest = json.dumps(packet.trials)
    for forbidden in ("private-local-seed", "label", "onsets", "case", "truth", "sweep",
                      "pulses", "silence", "pair-", "proxy", "LISTENING.md", "/Users/"):
        assert forbidden not in manifest
    for index, trial in enumerate(packet.trials):
        assert trial["sequence"] == index
        assert trial["question"] in ("", study.client.QUESTION)
        for item in trial["inputs"]:
            wav = packet.audio[item["id"]]
            assert sha256(wav).hexdigest() == item["sha256"]
            with wave.open(io.BytesIO(wav)) as audio:
                assert audio.getparams()[:4] == (1, 2, 16000, 96000)


def test_crossover_and_reversed_pairs(packet):
    first, second = packet.trials[3:15], packet.trials[15:27]
    answers = packet.key["answers"]
    assert {answers[t["trial"]]["case"] for t in packet.trials[:3]} == {"sweep", "pulses", "silence"}
    assert len({answers[t["trial"]]["case"] for t in first}) == 12
    assert sum(bool(t["question"]) for t in first) == 6
    for a, b in zip(first, second, strict=True):
        assert answers[a["trial"]] == answers[b["trial"]]
        assert a["question"] != b["question"]
        assert a["identity_sha256"] == b["identity_sha256"]
        assert [s["sha256"] for s in a["inputs"]] == [s["sha256"] for s in b["inputs"]]
    for trial in packet.trials[27:]:
        key = answers[trial["trial"]]
        original = next(
            t for t in first + second if answers[t["trial"]]["case"] == key["case"]
            and t["question"] == trial["question"]
        )
        if key["kind"] == "swap":
            assert key["truth"] == answers[original["trial"]]["truth"][::-1]
        else:
            assert key["kind"] == "identity"
            assert trial["identity_sha256"] != original["identity_sha256"]
            assert key["truth"] == answers[original["trial"]]["truth"]


def test_digest_mismatch_fails_before_dsp_and_probe_must_distinguish(packet):
    trial = packet.trials[0]
    with patch.object(study.dsp, "analyze_audio", side_effect=AssertionError):
        with pytest.raises(ValueError, match="digest"):
            study.run_trial(trial, {trial["inputs"][0]["id"]: b"wrong"})
    with patch.object(study, "_probe", return_value="unknown"):
        with pytest.raises(ValueError, match="probe"):
            study.run("seed")


def test_reject_unconfirmed_reordered_text_only_or_rerouted_results(packet):
    pair = next(t for t in packet.trials if len(t["inputs"]) == 2)
    receipt = study.run_trial(pair, packet.audio)
    study.verify_receipt(pair, receipt)
    for change in (
        {"sequence": -1}, {"mode": "other"}, {"model": "substitute"},
        {"runner": "other"}, {"transport": "text"}, {"sources": []},
        {"sources": receipt["sources"][::-1]}, {"sources": ["answer", "answer"]},
    ):
        with pytest.raises(ValueError):
            study.verify_receipt(pair, {**receipt, **change})
    for key in ("sha256", "id", "features", "slot"):
        altered = deepcopy(receipt)
        del altered["sources"][0][key]
        with pytest.raises(ValueError):
            study.verify_receipt(pair, altered)


def test_onset_score_counts_extras_and_omissions_once():
    errors, fp, fn = study.score_onsets([1, 2, 3], [1.01, 1.03, 2.05, 3.06])
    assert errors == pytest.approx([0.01, 0.05])
    assert (fp, fn) == (2, 1)
    assert study.score_onsets([], [1.0]) == ([], 1, 0)


def test_local_pilot_is_offline_reproducible_and_retains_only_requested_files(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("attempt to use network, profile or transport")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(study.client, "post_payload", forbidden)
    monkeypatch.setattr(study.listening_identity, "ListeningIdentityStore", forbidden)
    root = tmp_path / "run"
    report = study.run("replay", root)
    protocol = report["protocol"]
    assert (protocol["local_probes_passed"], protocol["main_trials"]) == (3, 24)
    assert (protocol["trials"], protocol["dsp_passes"]) == (41, 53)
    assert protocol["question_first"] == protocol["no_question_first"] == 6
    assert protocol["unchanged_focus_pairs"] == 12
    assert protocol["identities_matched"] == 8
    assert protocol["swaps_matched"] == 6
    assert protocol["wrong_label_rejected"] and protocol["speech_pass_withheld"]
    assert report["signal"]["annotated_source_windows"] == 9
    assert report["signal"]["matched"] == 9
    assert report["signal"]["missed"] == report["signal"]["extra"] == 0
    assert report["signal"]["silence_false_positives"] == 0
    assert report["usage"] == {"gpu_sessions": 0, "model_calls": 0, "network_calls": 0}
    assert "model quality" in report["not_measured"]
    assert (root.stat().st_mode & 0o077) == 0
    assert {p.name for p in root.iterdir()} == {"blind", "private"}
    manifest = (root / "blind/manifest.json").read_bytes()
    assert sha256(manifest).hexdigest() == report["manifest_sha256"]
    assert b"replay" not in manifest
    assert len(list((root / "blind").glob("*.wav"))) == 53
    assert not (root / "blind/key.json").exists()
    assert json.loads((root / "private/summary.json").read_bytes()) == report
    seed = json.loads((root / "private/key.json").read_bytes())["seed"]
    assert study.run(seed) == report
    with pytest.raises(FileExistsError):
        study.run(seed, root)
