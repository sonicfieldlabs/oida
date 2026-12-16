"""Public specialist requirements and the state of a selected deployment."""

import os
import platform

from akousma.capabilities import capability, reservation
from oida.specialists import deep


def reservation_mib(manifest):
    return max(
        manifest["measured_peak_memory_mib"],
        1024 * manifest.get("profile", {}).get("est_ram_gb", 0),
    )


# A model family can have several independently qualified exports.
REQUIREMENTS = {
    "omni_3b": ("qwen25-omni", "3b", "transformers", ["qwen_omni_utils"]),
    "omni_7b": ("qwen25-omni", "7b", "transformers", ["qwen_omni_utils"]),
    "music_flamingo": ("music-flamingo", "2601", "transformers", []),
    "audio_flamingo": ("audio-flamingo-3", "standard", "transformers", []),
    "bioacoustics": (
        "perch",
        "v2",
        "tf",
        ["label_map", "output_signature", "threshold"],
    ),
    "transcribe": ("qwen3-asr", "0.6b", "mlx", []),
    "tag_events": ("efficientat", "mn04_as", "torch", []),
    "track_beats": ("beat-this", "small0", "torch", []),
    "speech_quality": ("dnsmos", "p835", "onnx", []),
    "aesthetics": ("audiobox", "aesthetics", "torch", []),
}


def describe(
    task, identifier, entry, snapshot, *, failed=False, configured=False, think=False
):
    family, variant, backend, dependencies = REQUIREMENTS[task]
    profile = entry.get("manifest", {}).get("profile", {})
    manifest = entry.get("manifest", {})
    simulated = bool(entry.get("_fixture"))
    admitted = bool(manifest) and not failed and not simulated
    adapter = entry.get("adapter", identifier)
    whisper = adapter == "openai-whisper"
    if whisper:
        family, variant, backend = "whisper", entry["repository"].split("-")[-1], "cpu"
    elif task == "tag_events" and manifest:
        variant = identifier
    if think or identifier == deep.THINK:
        variant = "think"
        dependencies = ["non_lora_trainables", "peft_adapter", "peft"]
    source = deep.PROFILES[task][2] if task in deep.PROFILES else None
    model = entry.get("repository", source or adapter)
    if (
        not isinstance(model, str)
        or model.startswith(("/", ".", "~"))
        or model.count("/") > 1
    ):
        model = source or adapter
    backend = profile.get("runtime_backend", backend)
    research = (
        "flamingo" in task
        or profile.get("commercial_ok") is False
        or (task == "omni_3b" and not manifest)
    )
    enabled = os.getenv("OIDA_RESEARCH_PROFILE") == "noncommercial_research"
    heavy = task == "transcribe" or (task in deep.PROFILES and not simulated)
    resources = reservation(
        snapshot,
        "oida",
        identifier,
        reservation_mib(manifest) if manifest else None,
        heavy=heavy,
    )
    resources.update(
        backend="fixture" if simulated else backend,
        platforms={"mlx": ["macos-arm64"], "mps": ["macos-mps"], "cuda": ["cuda"]}.get(
            backend, []
        )
        if not simulated
        else [],
        dependencies=dependencies,
        weight_gb=None,
        min_ram_gb=profile.get("min_ram_gb"),
        estimated_ram_gb=profile.get("est_ram_gb"),
        measured_peak_mib=manifest.get("measured_peak_memory_mib")
        if admitted
        else None,
        peak_method=(
            "worker_peak_rss" if task in deep.PROFILES else "validation_receipt"
        )
        if admitted
        else None,
    )
    if task in {"audio_flamingo", "music_flamingo", "omni_3b"} and not simulated:
        resources["required_dtype"] = "torch.bfloat16"
        resources["dependencies"] = [
            *dependencies,
            "torch==2.15.0",
            "transformers==5.24.1",
        ]
        if task == "omni_3b":
            resources["dependencies"].append("qwen-omni-utils==0.0.9")
        elif variant == "think":
            resources["dependencies"].append("peft==0.18.1")
    if (
        admitted
        and entry.get("provisioning") == deep.CONTRACT
        and entry.get("measurement")
    ):
        device = entry["measurement"]["device_memory"]
        resources.update(
            dtype=entry["measurement"]["dtype"],
            device_peak_mib=device["peak_mib"],
            device_peak_method=device["method"],
            device_stage_max_bytes=dict(device["stage_max_bytes"]),
        )
    refusal = None
    if think:
        refusal = (
            "adapter_required",
            "Think requires separate trainables, adapter loading and validation.",
        )
    elif research and not enabled and not simulated:
        refusal = (
            "research_disabled",
            "Enable noncommercial research to use this deployment.",
        )
    elif failed or (configured and not manifest):
        refusal = (
            "unverified",
            "Specialist configuration or artifacts failed verification.",
        )
    elif not manifest:
        if task == "bioacoustics":
            refusal = (
                "unsupported_platform",
                "The reviewed cgeorgiaw/Perch export requires CUDA. No CPU or MPS export is qualified.",
            )
        elif task == "omni_7b":
            refusal = (
                "not_provisioned",
                "7B requires more headroom and independent qualification.",
            )
        else:
            refusal = ("not_provisioned", "No verified deployment for this variant.")
    elif not simulated and (
        (
            backend == "mlx"
            and (platform.system(), platform.machine()) != ("Darwin", "arm64")
        )
        or (backend == "mps" and platform.system() != "Darwin")
        or (backend == "cuda" and platform.system() == "Darwin")
    ):
        refusal = (
            "unsupported_platform",
            "The deployment backend is unsupported on this platform.",
        )
    ceiling = (
        deep.PROFILES[task][3]
        if task in deep.PROFILES
        else (60 if task == "transcribe" else 10)
    )
    if whisper:
        ceiling = None
    adjustable = []
    if task == "transcribe":
        adjustable = (
            ["language", "task"] if whisper else ["language", "alignment", "vad"]
        )
    elif task == "bioacoustics":
        adjustable = ["hop_seconds", "vectors", "spatial"]
    elif task in deep.PROFILES:
        adjustable = ["question"]
        if task.startswith("omni_"):
            adjustable.append("visual")
    return capability(
        identity=dict(
            task=task,
            provider="oida_specialists",
            family=family,
            variant=variant,
            model=model,
            deployment=identifier if manifest else None,
            revision=(manifest.get("components") or [{}])[0].get("revision"),
        ),
        installed=True if admitted else None,
        configured=configured or bool(manifest),
        admitted=admitted,
        loaded=False,
        simulated=simulated,
        refusal=refusal,
        resources=resources,
        usage=dict(
            execution="local",
            license=profile.get("license"),
            restrictions=profile.get("license_conditions"),
            research_required=research,
            research_enabled=enabled,
            confirmation_required=False,
            visual_consent_required=task.startswith("omni_"),
        ),
        controls=dict(
            operations=[task, "translate"] if whisper else [task],
            max_input_seconds=manifest.get("max_input_seconds", ceiling),
            sample_rate_hz=profile.get("sample_rate_hz"),
            channels=profile.get("channels"),
            max_tensor_seconds=5 if task == "bioacoustics" else None,
            adjustable=adjustable,
            fixed={},
            seed_mode="unused",
            cancellation="cooperative",
        ),
        evidence=dict(
            qualification="synthetic"
            if simulated
            else "validation_receipt"
            if admitted
            else "unverified",
            verified=admitted,
            exercised=[task] if admitted else [],
            receipt=manifest.get("validation_receipt") if admitted else None,
            source=source,
            **(
                {
                    "reviewed_export": deep.PERCH_EXPORT,
                    "export_revision": deep.PERCH_REVISION,
                    "required_accelerator": "cuda",
                }
                if task == "bioacoustics" and not manifest
                else {}
            ),
            limitations=["No general accuracy claim."] if admitted else [],
        ),
    )
