"""Offline blind pilot. Run from the checkout with python -m scripts.listening_study."""

from __future__ import annotations

import argparse
import io
import json
import math
import platform
import random
import secrets
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import akouo_contract
import numpy as np
import scipy
import soundfile as sf

from bench_adapter import client
from harness.akouo import command as akouo_command
from oida import covenant, dsp, listening, listening_identity
from oida.contracts import AudioDataRef, AudioSegment, AudioSourceDescriptor
from oida.covenant import CovenantEngine, parse_covenant
from oida.listening_identity import ListeningIdentitySnapshot
from scripts import listening_study_signals as signals

MODE = "signal-inspection-listening"
ORIENTATIONS = (
    "",
    "Attend to short attacks and the gaps between them.",
    "Attend to sustained texture and changes in spectral balance.",
)
TOLERANCE_S = 0.050
FEATURES = ("peakDbfs", "rmsDbfs", "silenceRatio", "spectralCentroidHz", "onsetTimes")


@dataclass
class Packet:
    trials: list[dict]
    audio: dict[str, bytes]
    key: dict


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


IDENTITIES = {
    _digest(text.encode()): ListeningIdentitySnapshot(text, _digest(text.encode()))
    for text in ORIENTATIONS
}


def _protocol() -> dict:
    return {
        "schema": "oida/offline-pilot/v1",
        "runner": "oida-dsp",
        "transport": "memory-wav",
        "mode": MODE,
        "command": "/tech",
        "model": None,
        "output_tokens": 0,
        "input": {"format": "PCM_16", "rate": signals.RATE, "channels": 1, "frames": signals.FRAMES},
        "runtime": {
            "python": platform.python_version(), "numpy": np.__version__, "scipy": scipy.__version__,
            "soundfile": sf.__version__, "libsndfile": sf.__libsndfile_version__,
            "akouo_contract": akouo_contract.__version__,
        },
        "revision": {
            path.name: _digest(path.read_bytes()) for path in map(
                Path, (__file__, signals.__file__, dsp.__file__, client.__file__, listening.__file__,
                       akouo_command.__file__, listening_identity.__file__, covenant.__file__)
            )
        },
    }


def make_packet(seed: str) -> Packet:
    """Blind once per presentation. The sequence and key never enter DSP."""
    rng = random.Random(seed)
    probes, cases = signals.corpus()
    audio, answers, trials = {}, {}, []

    def opaque():
        return UUID(int=rng.getrandbits(128), version=4).hex

    def add(kind, name, sources, focused=False, orientation=0):
        trial_id = opaque()
        inputs, truth = [], []
        for slot, signal in zip("AB", sources):
            uid = opaque()
            audio[uid] = signal.wav
            inputs.append({"slot": slot, "id": uid, "sha256": _digest(signal.wav)})
            truth.append({"label": signal.label, "onsets": signal.onsets})
        trials.append({
            "trial": trial_id, "sequence": len(trials), "inputs": inputs,
            "question": client.QUESTION if focused else "",
            "identity_sha256": _digest(ORIENTATIONS[orientation].encode()),
        })
        answers[trial_id] = {"kind": kind, "case": name, "truth": truth}

    for name in rng.sample(list(probes), len(probes)):
        add("probe", name, (probes[name],))
    order = rng.sample(list(cases), len(cases))
    # Cross-over in two blocks. Exactly half get the question first.
    for block in (0, 1):
        for i, name in enumerate(order):
            add("main", name, cases[name], focused=(i + block) % 2 == 1)
    controls = []
    for name, sources in cases.items():
        if len(sources) == 2:
            controls.extend(("swap", name, sources[::-1], focus, 0) for focus in (False, True))
        if name in {"transient", "texture"}:
            controls.extend(
                ("identity", name, sources, focus, i)
                for i in (1, 2) for focus in (False, True)
            )
    rng.shuffle(controls)
    for control in controls:
        add(*control)
    return Packet(trials, audio, {"seed": seed, "answers": answers})


def _probe(samples: np.ndarray) -> str:
    """Identify the three known families from samples alone, without IDs or digests."""
    if not np.any(samples):
        return "silence"
    active = np.max(np.abs(samples.reshape(-1, signals.RATE // 50)), axis=1) > 0.05
    if np.count_nonzero(active & ~np.r_[False, active[:-1]]) == 3 and active.mean() < 0.1:
        return "pulses"
    crossings = np.count_nonzero(np.diff(np.signbit(samples.reshape(6, -1)), axis=1), axis=1)
    if active.all() and np.all(np.diff(crossings) > 0):
        return "sweep"
    return "unknown"


def _measure(wav: bytes, item: dict, question: str, identity: ListeningIdentitySnapshot, probe: bool):
    actual = _digest(wav)
    if actual != item["sha256"]:
        raise ValueError("attachment digest mismatch")
    with sf.SoundFile(io.BytesIO(wav)) as f:
        if (f.format, f.subtype, f.frames, f.samplerate, f.channels) != (
            "WAV", "PCM_16", signals.FRAMES, signals.RATE, 1
        ):
            raise ValueError("unexpected audio recipe")
        samples = f.read(dtype="float32", always_2d=True)
    if samples.shape != (signals.FRAMES, 1):
        raise ValueError("incomplete decode")
    features = dsp.analyze_audio(dsp.AudioData(samples, signals.RATE, 1, signals.SECONDS))
    uid = item["id"]
    report = {
        "source": {"path": uid},
        "dsp": {
            "sampleRate": signals.RATE, "channelCount": 1, "durationSeconds": signals.SECONDS,
            "features": {field: getattr(features, field) for field in FEATURES},
        },
    }
    command = akouo_command.build_command_output(report, "/tech", question or None, mode=MODE)
    if [output["listening_mode"] for output in command["outputs"]] != [MODE]:
        raise ValueError("unexpected listening mode")
    # Use a fixed synthetic epoch only inside the ephemeral event. Never load a
    # user profile, read a source path, or archive the event.
    segment = AudioSegment(
        uid, AudioSourceDescriptor("generated", uid), "2000-01-01T00:00:00Z",
        signals.SECONDS * 1000, signals.RATE, 1, "wav", AudioDataRef("memory", sha256=actual), 16,
    )
    event = listening.listening_event_from_report(
        report, command_output=command, segment=segment, route_preset_id="signal",
        privacy_mode="ephemeral", raw_audio_policy="not_stored",
        listening_identity=identity.event_block(), identity_text=identity.text,
    )
    if event.listening_identity["sha256"] != identity.sha256 or event.features["onsetTimes"] is None:
        raise ValueError("incomplete local event")
    save = client.build_save_benchmark_payload(
        blind_object_name=uid, command_output=command, model_id="oida-dsp",
        provider="local", modality="signal-measurement", focused=bool(question),
    )
    result = {
        "slot": item["slot"], "id": uid, "sha256": actual, "features": event.features,
        "save_sha256": _digest(_json(save)),
    }
    if probe:
        result["detected"] = _probe(samples)
    return result


def run_trial(trial: dict, audio: dict[str, bytes], *, probe=False) -> dict:
    """No answer key, user data, HTTP transport or provider is available here."""
    if trial["question"] not in ("", client.QUESTION) or trial["identity_sha256"] not in IDENTITIES:
        raise ValueError("unknown question or identity")
    inputs = trial["inputs"]
    if [item["slot"] for item in inputs] not in (["A"], ["A", "B"]):
        raise ValueError("unexpected source sequence")
    if any(item["id"] not in audio or _digest(audio[item["id"]]) != item["sha256"] for item in inputs):
        raise ValueError("attachment digest mismatch")
    identity = IDENTITIES[trial["identity_sha256"]]
    return {
        "trial": trial["trial"], "sequence": trial["sequence"],
        "runner": "oida-dsp", "transport": "memory-wav", "mode": MODE, "model": None,
        "question": trial["question"], "identity_sha256": identity.sha256,
        "sources": [
            _measure(audio[item["id"]], item, trial["question"], identity, probe)
            for item in inputs
        ],
    }


def verify_receipt(trial: dict, receipt: dict) -> None:
    for field in ("trial", "sequence", "question", "identity_sha256"):
        if receipt.get(field) != trial[field]:
            raise ValueError("trial or sequence mismatch")
    if (receipt.get("runner"), receipt.get("transport"), receipt.get("mode"), receipt.get("model", "")) != (
        "oida-dsp", "memory-wav", MODE, None
    ):
        raise ValueError("unexpected route")
    sources = receipt.get("sources")
    if not isinstance(sources, list) or not sources or len(sources) != len(trial["inputs"]):
        raise ValueError("missing audio receipt")
    for expected, actual in zip(trial["inputs"], sources, strict=True):
        if not isinstance(actual, dict) or any(actual.get(k) != v for k, v in expected.items()):
            raise ValueError("unconfirmed source or wrong order")
        data = actual.get("features")
        if (
            not isinstance(data, dict) or not all(key in data for key in FEATURES)
            or data.get("sample_rate") != signals.RATE or data.get("channels") != 1
            or data.get("duration_s") != signals.SECONDS or not isinstance(data["onsetTimes"], list)
        ):
            raise ValueError("missing signal measurements")


def score_onsets(expected: list, observed: list) -> tuple[list[float], int, int]:
    """One-to-one nearest matches. Fixture events are separated by >2 tolerances."""
    pending = list(observed)
    errors = []
    for onset in expected:
        if not pending:
            break
        closest = min(pending, key=lambda value: abs(value - onset))
        if abs(closest - onset) <= TOLERANCE_S + 1e-12:
            errors.append(abs(closest - onset))
            pending.remove(closest)
    return errors, len(pending), len(expected) - len(errors)


def _wilson(hits: int, n: int) -> list[float]:
    z = 1.96
    p = hits / n
    middle = p + z**2 / (2 * n)
    half = z * math.sqrt(p * (1 - p) / n + z**2 / (4 * n**2))
    return [round((middle + sign * half) / (1 + z**2 / n), 4) for sign in (-1, 1)]


def _json(data) -> bytes:
    return (json.dumps(data, sort_keys=True, allow_nan=False, indent=2) + "\n").encode()


def _negative_controls(packet: Packet) -> dict:
    # Mislabeled A/B files must fail before the first DSP pass.
    pair = next(t for t in packet.trials if len(t["inputs"]) == 2)
    a, b = pair["inputs"]
    try:
        run_trial(pair, {a["id"]: packet.audio[b["id"]], b["id"]: packet.audio[a["id"]]})
    except ValueError as exc:
        if str(exc) != "attachment digest mismatch":
            raise
    else:
        raise ValueError("wrong label was accepted")
    # A denied speech route is a policy check, not a test of voice detection.
    gate = CovenantEngine(parse_covenant("- ignore: speech"))
    if not gate.forbids_speech() or gate.filter_passes(["speech", "transcribe"])[0]:
        raise ValueError("speech route was not withheld")
    return {"wrong_label_rejected": True, "speech_pass_withheld": True}


def summarize(packet: Packet, receipts: list[dict]) -> dict:
    answers = packet.key["answers"]
    by_case, swaps, identities = {}, [], []
    probe_count = 0
    total_inputs = 0
    for index, (trial, receipt) in enumerate(zip(packet.trials, receipts, strict=True)):
        verify_receipt(trial, receipt)
        if trial["sequence"] != index:
            raise ValueError("nonconsecutive trial sequence")
        answer = answers[trial["trial"]]
        name, kind = answer["case"], answer["kind"]
        sources = receipt["sources"]
        total_inputs += len(sources)
        measurements = [(s["sha256"], s["features"]) for s in sources]
        focus = bool(trial["question"])
        if kind == "probe":
            if sources[0].get("detected") != name:
                raise ValueError("transport probe failed")
            probe_count += 1
        elif kind == "main":
            group = by_case.setdefault(name, {})
            if focus in group:
                raise ValueError("duplicate focus condition")
            group[focus] = (measurements, answer["truth"])
        elif kind == "swap":
            swaps.append(measurements == by_case[name][focus][0][::-1])
        elif kind == "identity":
            identities.append(measurements == by_case[name][focus][0])
        else:
            raise ValueError("unknown trial kind")
    if (probe_count, len(by_case), len(swaps), len(identities)) != (3, 12, 6, 8):
        raise ValueError("incomplete pilot")
    same, first_question = 0, 0
    errors, details = [], []
    # Score each annotated source once, without doubling N for the other focus,
    # identity variants, probes or reversed order.
    for group in by_case.values():
        if set(group) != {False, True}:
            raise ValueError("missing condition")
        first_question += int(next(iter(group)))
        same += group[False] == group[True]
        measurements, truth = group[False]
        for (_, data), ref in zip(measurements, truth, strict=True):
            if ref["onsets"] is None:
                continue
            diffs, fp, fn = score_onsets(ref["onsets"], data["onsetTimes"])
            errors.extend(diffs)
            details.append({"source": ref["label"], "matched": len(diffs), "extra": fp, "missed": fn})
    tp = len(errors)
    fp = sum(row["extra"] for row in details)
    fn = sum(row["missed"] for row in details)
    return {
        "protocol": {
            "trials": len(receipts), "dsp_passes": total_inputs,
            "local_probes_passed": probe_count, "main_trials": 2 * len(by_case),
            "question_first": first_question, "no_question_first": len(by_case) - first_question,
            "unchanged_focus_pairs": same, "focus_pairs": len(by_case),
            "unchanged_fraction_wilson95": _wilson(same, len(by_case)),
            "swap_checks": len(swaps), "swaps_matched": sum(swaps),
            "identity_checks": len(identities), "identities_matched": sum(identities),
        },
        "signal": {
            "tolerance_ms": 1000 * TOLERANCE_S, "annotated_source_windows": len(details),
            "matched": tp, "extra": fp, "missed": fn,
            "precision": round(tp / (tp + fp), 4) if tp + fp else None,
            "recall": round(tp / (tp + fn), 4) if tp + fn else None,
            "mean_absolute_error_ms": round(1000 * sum(errors) / tp, 3) if tp else None,
            "silence_false_positives": sum(d["extra"] for d in details if d["source"] == "zero"),
            "per_source": details,
        },
        "usage": {"model_calls": 0, "network_calls": 0, "gpu_sessions": 0},
        "not_measured": [
            "model quality", "model audio delivery", "human ratings", "speech detection",
            "real recordings", "provider usage", "latency", "peak memory", "missed buffers",
        ],
    }


def run(seed: str, output: Path | None = None) -> dict:
    """No persisted data unless the caller requests a new directory."""
    client.validate_fixtures()
    packet = make_packet(seed)
    manifest = _json({"protocol": _protocol(), "trials": packet.trials})
    if output is not None:
        output.mkdir(mode=0o700, exist_ok=False)
        blind, private = output / "blind", output / "private"
        blind.mkdir(mode=0o700)
        private.mkdir(mode=0o700)
        (private / "key.json").write_bytes(_json(packet.key))
        (blind / "manifest.json").write_bytes(manifest)
        for uid, data in packet.audio.items():
            (blind / f"{uid}.wav").write_bytes(data)
    controls = _negative_controls(packet)
    receipts = []
    for trial in packet.trials:
        probe = trial["sequence"] < 3
        receipt = run_trial(trial, packet.audio, probe=probe)
        verify_receipt(trial, receipt)
        if probe and receipt["sources"][0]["detected"] != packet.key["answers"][trial["trial"]]["case"]:
            raise ValueError("transport probe failed")
        receipts.append(receipt)
        if output is not None:
            (private / f"{trial['trial']}.json").write_bytes(_json(receipt))
    summary = summarize(packet, receipts)
    summary["protocol"].update(controls)
    summary["manifest_sha256"] = _digest(manifest)
    if output is not None:
        (private / "summary.json").write_bytes(_json(summary))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", help="private replay seed, defaults to fresh randomness")
    parser.add_argument("--output", type=Path, help="new local folder for blind packet and private key")
    args = parser.parse_args()
    summary = run(args.seed or secrets.token_hex(32), args.output)
    print(_json(summary).decode(), end="")
    checks = summary["protocol"]
    if (checks["question_first"], checks["unchanged_focus_pairs"], checks["swaps_matched"],
            checks["identities_matched"]) != (6, 12, 6, 8):
        raise SystemExit("protocol mismatch")


if __name__ == "__main__":
    main()
