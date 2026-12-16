"""Explicit deployment profiles and bounded views for specialist listening."""

import hashlib
import math
import os
from pathlib import Path
import sys

THINK = "audio-flamingo-3-think"
CONTRACT = "oida/deep-validation/v3"
PERCH_EXPORT = "cgeorgiaw/Perch"
PERCH_REVISION = "c3c3c816976a6c1bb75140b8fbaef7397a6f708f"

PROFILES = {
    "bioacoustics": ("perch-v2", "Perch 2.0", "google-research/perch-hoplite", 60),
    "audio_flamingo": (
        "audio-flamingo-3",
        "Audio Flamingo 3",
        "nvidia/audio-flamingo-3-hf",
        600,
    ),
    "music_flamingo": (
        "music-flamingo-2601",
        "Music Flamingo",
        "nvidia/music-flamingo-2601-hf",
        1200,
    ),
    "omni_3b": ("qwen25-omni-3b", "Qwen2.5 Omni 3B", "Qwen/Qwen2.5-Omni-3B", 60),
    "omni_7b": ("qwen25-omni-7b", "Qwen2.5 Omni 7B", "Qwen/Qwen2.5-Omni-7B", 60),
}


def install_mocks(runtime):
    if os.getenv("OIDA_DEEP_MOCK") != "1":
        return
    worker = Path(__file__).with_name("deep_worker.py")
    sha = hashlib.sha256(worker.read_bytes()).hexdigest()
    for task, (adapter, _, _, seconds) in PROFILES.items():
        identifier = "mock-" + adapter
        manifest = dict(
            contract="earworm/model-deployment/v1",
            owner="oida",
            id=identifier,
            adapter=identifier,
            capabilities=[task],
            components=[dict(id="fixture", revision=sha, sha256=sha)],
            runtime_revision=sha,
            license_review="synthetic",
            validation_receipt="synthetic",
            enabled=True,
            provisioned=True,
            max_input_seconds=seconds,
            max_output_seconds=0,
            measured_peak_memory_mib=256,
        )
        runtime.registry.register_adapter(identifier, [task], verify=lambda _: [])
        runtime.registry.admit(manifest)
        runtime.entries[(task, identifier)] = dict(
            _fixture=True,
            task=task,
            adapter=identifier,
            repository=identifier,
            python=sys.executable,
            checkpoint=str(worker),
            manifest=manifest,
        )
        runtime.defaults.setdefault(task, identifier)


def verify(entry):
    adapter, _, repo, seconds = PROFILES[entry["task"]]
    manifest = entry["manifest"]
    if entry["task"] in {"audio_flamingo", "music_flamingo", "omni_3b"}:
        if entry.get("provisioning") != CONTRACT:
            raise ValueError("Revalidate this specialist against the current worker")
        if entry["task"] == "audio_flamingo" and manifest["id"] == THINK:
            adapter = THINK
        if manifest["id"] != adapter:
            raise ValueError("Invalid deployment identity")
    if entry["task"] == "omni_7b":
        raise ValueError("No qualified 7B deployment on this host")
    profile = manifest["profile"]
    if (
        entry["repository"] != repo
        or profile["repo_or_package"] != repo
        or manifest["adapter"] != adapter
        or profile["category"] != "understanding"
        or manifest["max_input_seconds"] > seconds
    ):
        raise ValueError("Wrong specialist profile")
    if ("flamingo" in adapter or entry["task"] == "omni_3b") and profile[
        "commercial_ok"
    ] is not False:
        raise ValueError("Research weights")
    if (
        not profile["commercial_ok"]
        and os.getenv("OIDA_RESEARCH_PROFILE") != "noncommercial_research"
    ):
        raise ValueError("Research profile disabled")
    if entry["task"] == "bioacoustics":
        if (
            manifest["components"][0]["id"] == PERCH_EXPORT
            or manifest["components"][0]["revision"] == PERCH_REVISION
        ):
            raise ValueError(
                "This Perch export requires CUDA and separate qualification"
            )
        if (
            profile["runtime_backend"] != "tf"
            or entry["labels"] not in entry["files"]
            or not math.isfinite(entry["threshold"])
        ):
            raise ValueError("Perch requires TensorFlow, a label map and a threshold")
        for key in ["embedding", "logits"]:
            if not entry["outputs"][key]:
                raise ValueError("Missing output mapping")
    if profile["gated_hf"] and not entry.get("grant"):
        raise ValueError("Missing access grant")
    if any(
        p.is_file() and str(p) not in entry["files"]
        for p in Path(entry["checkpoint"]).parent.rglob("*")
    ):
        raise ValueError("Unbound model file")


def options(task, entry, request):
    opts = dict(
        variant=entry.get("variant"),
        mock=entry["repository"].startswith("mock-"),
        question=request.get("question"),
        device=entry["manifest"].get("profile", {}).get("runtime_backend", "cpu"),
    )
    if task == "bioacoustics":
        opts.update(
            hop=request.get("hop", 5),
            vectors=request.get("vectors", False),
            spatial=request.get("spatial", False),
        )
        for k in ("labels", "threshold", "outputs", "signature", "input_key"):
            if k in entry:
                opts[k] = entry[k]
    visual = request.get("visual")
    if visual:
        if (
            not task.startswith("omni_")
            or not visual["consent"]
            or not os.getenv("OIDA_VISUAL_ROOT")
        ):
            raise ValueError("Visual source not authorized")
        src = Path(visual["path"]).resolve(strict=True)
        if (
            not src.is_relative_to(
                Path(os.environ["OIDA_VISUAL_ROOT"]).resolve(strict=True)
            )
            or not src.is_file()
            or src.stat().st_size > 32 * 1024**2
            or src.suffix.lower()
            not in (
                [".jpg", ".png", ".jpeg"]
                if visual["kind"] == "image"
                else [".mp4", ".mov"]
            )
        ):
            raise ValueError("Invalid visual input")
        opts["visual"] = {**visual, "path": str(src)}
    return opts


def stage_visual(options, tmp):
    visual = options.get("visual")
    if visual:
        source = Path(visual["path"])
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != visual["sha256"]:
            raise ValueError("Visual input changed")
        target = tmp / ("visual" + source.suffix)
        target.write_bytes(data)
        visual["path"] = str(target)
