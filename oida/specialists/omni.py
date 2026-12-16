"""Offline identity and admission checks for reviewed deep specialist snapshots."""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil

from oida.specialists import deep, flamingo_pins

REVISION = "f75b40e3da2003cdd6e1829b1f420ca70797c34e"
MODEL = {
    ".gitattributes": "11ad7efa24975ee4b0c3c3a38ed18737f0658a5f75a0a96787b576a78a023361",
    "LICENSE": "ae8ef9d3fb476f735d9b9abeaab73b7f778b121c77427cd918ec3da01eefbc44",
    "README.md": "9b436a82898fa8f1e8559d1aea114052e7d471c4a5319676e033cbacc08ebcc1",
    "added_tokens.json": "e81a2cc3bd867a1217019eed202d1d8a07e1063ece716f22060dda14f6cc07d8",
    "chat_template.json": "1933f7ca08e6503460e981d9037ddc0b851196abfa3aceea52d6ee0c0fdfd9f0",
    "config.json": "20790f362c37a1718a3e764f597ae33dfc20177399762018dffaabf8321d4dd1",
    "generation_config.json": "b9acf52072249e0e1850541d51ca4c85a30b9d7e23c2f2093ec0fb4139059ac7",
    "merges.txt": "8831e4f1a044471340f7c0a83d7bd71306a5b867e95fd870f74d0c5308a904d5",
    "model-00001-of-00003.safetensors": "349972cebff443030e9e96e1e930d7230979c6961cf046fa29fc580e4bcf49a6",
    "model-00002-of-00003.safetensors": "b29a76dfefb3aa33a5bd0faa19c681d039a44de57223653ea0e933df728c6d8c",
    "model-00003-of-00003.safetensors": "8f2138170a87ec604b53232491a96d6dcf19e0724aca37e69aace143e508b170",
    "model.safetensors.index.json": "5b7629198e2ef80e37612a491d9bfd71639d2f212632d36d8ab086922e74e129",
    "preprocessor_config.json": "b47055ce61463ce143e9aab741d55c0aa520801a0a5d63be73c5b17cecb6bc69",
    "special_tokens_map.json": "dc241604d085780a33f760f69c47e6622451104c20eee3cd3a12b6e884b43f44",
    "spk_dict.pt": "6a05609b28f5d42b7b748f0f07592545c8f1f6885b9ae8fff64baf56e86b2a18",
    "tokenizer.json": "8441917e39ae0244e06d704b95b3124795cec478e297f9afac39ba670d7e9d99",
    "tokenizer_config.json": "569aa7a9171e36dfff80f0a7550ab0c9c09e46ac840fea5030641417394fb0d2",
    "vocab.json": "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910",
}

TASK = "omni_3b"
ADAPTER, _, REPO, LIMIT = deep.PROFILES[TASK]
CONTRACT = deep.CONTRACT
INDEX = "model.safetensors.index.json"
WORKER = "9c085c507a33bf717d28e230d223e91066cc8b9bd1bfa9a17bac110beddaed96"
PYTHON = "747ca8797fea0949368e9e39d0f75b1eeadbae6c24edadda792ae22299e47a01"
LOCK = "7a1de39662aeaa2d5ce7e12bcbfd1a940ad2b92c3ac4032f8b946178f65e4096"
PACKAGES = "e1c6cb98d11e249845b16a4864ae91c97a8bf724e78fdb5566c9fb94ccfc8ef4"
FIXTURE = "six-sections-pcm16-16000-v1.wav"
SOURCE = "e5458c7fa7ea1222b7d5951b8d2c37ef47c1be4e7a608e3e3e1b3bb222cac11d"
VIEW = "94e753cf823c59d28f87d992efddefb64c4c9528493ab0f97ab7a27f3e644e41"
QUESTION = "Describe what you hear, in order, with approximate times. Name any pitches or chords."
PROFILE = "noncommercial_research"


@dataclass(frozen=True)
class Recipe:
    task: str
    adapter: str
    repository: str
    revision: str
    files: dict
    checkpoint: str
    license_file: str
    reservation_gib: int
    model_class: str


def recipe(variant):
    if variant == "omni":
        return Recipe(
            TASK,
            ADAPTER,
            REPO,
            REVISION,
            MODEL,
            INDEX,
            "LICENSE",
            14,
            "Qwen2_5OmniThinkerForConditionalGeneration",
        )
    if variant not in ("standard", "think", "music"):
        raise ValueError("Unknown specialist variant")
    music = variant == "music"
    task = "music_flamingo" if music else "audio_flamingo"
    adapter, _, repo, _ = deep.PROFILES[task]
    pins = flamingo_pins.PINS[repo.split("/")[1]]
    files = {
        k: v
        for k, v in pins["files"].items()
        if variant == "think" or not k.startswith("think/")
    }
    return Recipe(
        task,
        deep.THINK if variant == "think" else adapter,
        repo,
        pins["revision"],
        files,
        "model.safetensors" if music else INDEX,
        next(k for k in files if k.endswith(".docx") and " " not in k),
        23 if variant == "think" else 22,
        "MusicFlamingoForConditionalGeneration"
        if music
        else "AudioFlamingo3ForConditionalGeneration",
    )


def review(variant="omni"):
    spec = recipe(variant)
    return dict(
        status="reviewed",
        variant=variant,
        repository=spec.repository,
        revision=spec.revision,
        license="Qwen Research License Agreement"
        if variant == "omni"
        else "NVIDIA OneWay Noncommercial License",
        license_sha256=spec.files[spec.license_file],
        card_sha256=spec.files["README.md"],
        gated_hf=False,
        grant_required=False,
        profile=PROFILE,
        commercial_ok=False,
    )


def model_files(directory, variant="omni"):
    spec = recipe(variant)
    members = list(directory.rglob("*"))
    if (
        directory.is_symlink()
        or any(p.is_symlink() for p in members)
        or {str(p.relative_to(directory)) for p in members if not p.is_dir()}
        != set(spec.files)
        or any(not (directory / n).is_file() for n in spec.files)
    ):
        raise ValueError("Expected the complete reviewed model with no additions")
    if spec.checkpoint == INDEX:
        shards = set(json.loads((directory / INDEX).read_text())["weight_map"].values())
        if shards != {
            n for n in spec.files if n.endswith(".safetensors") and "/" not in n
        }:
            raise ValueError("Incomplete shard set")
    if variant == "think":
        config = json.loads((directory / "think/adapter_config.json").read_text())
        if (
            config["base_model_name_or_path"] != spec.repository
            or config["peft_type"] != "LORA"
        ):
            raise ValueError("Adapter does not match the pinned base")
    return {str(directory / name): h for name, h in spec.files.items()}


def package_digest(lib, digest):
    # RECORD contains path-dependent installer script hashes. Bind every other
    # package file including native extensions, .pth, data and any added files.
    rows = {}
    if lib.is_symlink():
        raise ValueError("Unexpected library link")

    def fail(error):
        raise error

    for base, dirs, names in os.walk(lib, onerror=fail):
        for name in dirs + names:
            p = Path(base) / name
            if p.is_symlink():
                raise ValueError("Unexpected package link")
            if name in dirs or (
                name == "RECORD" and p.parent.name.endswith(".dist-info")
            ):
                continue
            rows[str(p.relative_to(lib))] = digest(p)
    return hashlib.sha256(
        "".join(k + "\0" + v + "\n" for k, v in sorted(rows.items())).encode()
    ).hexdigest()


def bindings(root, digest, variant="omni"):
    if os.getenv("OIDA_RESEARCH_PROFILE") != PROFILE:
        raise ValueError("Explicit research profile required")
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise ValueError("Unqualified runtime")
    env = root / "env"
    python = env / "bin/python"
    cfg = env / "pyvenv.cfg"
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or env.is_symlink() or (env / "bin").is_symlink() or cfg.is_symlink():
        raise ValueError("Invalid runtime")
    settings = dict(line.split(" = ", 1) for line in cfg.read_text().splitlines())
    if (
        settings.get("include-system-site-packages") != "false"
        or settings.get("home") != str(python.resolve(strict=True).parent)
        or settings.get("version_info") != "3.13.18"
    ):
        raise ValueError("Isolated environment required")
    files = model_files(root / "model", variant)
    worker = Path(__file__).with_name("deep_worker.py")
    files.update(
        {
            str(worker): WORKER,
            str(python.resolve(strict=True)): PYTHON,
            str(root / "environment.lock"): LOCK,
            str(root / FIXTURE): SOURCE,
        }
    )
    if any(digest(p) != h for p, h in files.items()):
        raise ValueError("Unreviewed artifact")
    if json.loads((root / "license-review.json").read_text()) != review(variant):
        raise ValueError("Invalid licence review")
    if package_digest(env / "lib", digest) != PACKAGES:
        raise ValueError("Unreviewed worker packages")
    for path in [
        cfg,
        Path(ffmpeg).resolve(strict=True),
        root / "license-review.json",
        Path(__file__),
        Path(__file__).with_name("runtime.py"),
        Path(deep.__file__),
        Path(flamingo_pins.__file__),
    ]:
        files[str(path)] = digest(path)
    return files


def base(root, variant="omni"):
    spec = recipe(variant)
    return dict(
        task=spec.task,
        variant=variant,
        adapter=spec.adapter,
        repository=spec.repository,
        provisioning=CONTRACT,
        checkpoint=str(root / "model" / spec.checkpoint),
        python=str(root / "env/bin/python"),
        license=str(root / "license-review.json"),
        environment_lock=str(root / "environment.lock"),
        receipt=str(root / "validation.json"),
    )


def profile(root, variant="omni"):
    spec = recipe(variant)
    return dict(
        category="understanding",
        repo_or_package=spec.repository,
        backend="transformers",
        runtime_backend="mps",
        worker_env=str(root / "env"),
        license=review(variant)["license"],
        license_url=f"https://huggingface.co/{spec.repository}/blob/{spec.revision}/{spec.license_file}",
        license_conditions="Local noncommercial research and evaluation only.",
        commercial_ok=False,
        gated_hf=False,
        min_ram_gb=spec.reservation_gib,
        est_ram_gb=spec.reservation_gib,
        measured_host=f"{platform.machine()} macOS {platform.mac_ver()[0]}",
        sample_rate_hz=16000,
        channels=1,
        modalities=["audio"],
    )


def validate_output(value):
    if len(json.dumps(value, allow_nan=False).encode()) > 256 * 1024:
        raise ValueError("Oversized worker response")
    result = value["result"]
    peak = value["peak_memory_mib"]
    wall = value["wall_seconds"]
    if (
        value["source_sha256"] != SOURCE
        or value["view_sha256"] != VIEW
        or value["duration_seconds"] != LIMIT
        or value["sample_rate_hz"] != 16000
        or value["transformations"] != ["mono", "resample_16000"]
        or type(peak) is not int
        or peak <= 0
        or type(wall) not in (int, float)
        or not 0 < wall <= 900
        or result["mock"] is not False
        or result["status"] != "hypotheses"
        or not isinstance(result["text"], str)
        or not result["text"].strip()
        or len(result["text"]) > 4096
        or result["windows"]
        != [dict(start_seconds=i, end_seconds=i + 30) for i in (0, 30)]
    ):
        raise ValueError("Invalid real validation result")


def check_measurement(variant, value, *, validation=True):
    spec = recipe(variant)
    data = value["measurement"]
    if not isinstance(data, dict):
        raise ValueError("Missing real device measurements")
    from oida.specialists.deep_worker import generation_budget

    gen = data["generation"]
    budget = generation_budget(variant, value["duration_seconds"])
    memory = data["device_memory"]
    stages = memory["stage_max_bytes"]
    required = {"before_load", "base", "loaded", "prefill", "end"}
    if validation or memory["logits_samples"] > 1:
        required.add("decode")
    if (
        data["deployment"] != spec.adapter
        or data["variant"] != variant
        or data["dtype"] != "torch.bfloat16"
        or data["output"] != "text"
        or data["model_class"] != spec.model_class
        or data["adapter_tensors"] != (392 if variant == "think" else 0)
        or data["non_lora_tensors"] != (1 if variant == "think" else 0)
        or memory["method"] != "torch.mps.driver_allocated_memory"
        or set(stages) != required
        or any(
            type(v) is not int or v < (0 if k == "before_load" else 1)
            for k, v in stages.items()
        )
        or type(memory["logits_samples"]) is not int
        or not (2 if validation else 1) <= memory["logits_samples"] <= budget
        or gen["token_budget"] != budget
        or type(gen["generated_tokens"]) is not int
        or not 1 <= gen["generated_tokens"] <= budget
        or type(gen["discarded_steps"]) is not int
        or gen["discarded_steps"] not in (0, 1)
        or (gen["discarded_steps"] and gen["stop"] not in {"eos", "loop"})
        or gen["generated_tokens"] + gen["discarded_steps"] != memory["logits_samples"]
        or gen["stop"] not in {"eos", "budget", "loop", "other"}
        or (gen["stop"] == "budget" and gen["generated_tokens"] != budget)
        or not 0 < gen["input_tokens"] <= gen["context_tokens"] - budget
        or (validation and variant != "omni" and gen["feature_frames"] != [3000, 3000])
        or memory["peak_mib"] != (max(stages.values()) + 2**20 - 1) // 2**20
        or max(memory["peak_mib"], value["peak_memory_mib"])
        > spec.reservation_gib * 1024
        or min(
            memory["available_before_bytes"],
            memory["recommended_bytes"] - stages["before_load"],
        )
        < (11 if variant == "omni" else 19 if variant == "think" else 18) * 2**30
    ):
        raise ValueError("Unverified specialist execution or insufficient reservation")


def receipt(root, files, value, variant="omni"):
    spec = recipe(variant)
    validate_output(value)
    check_measurement(variant, value)
    return dict(
        contract=CONTRACT,
        task=spec.task,
        status="passed",
        variant=variant,
        repository=spec.repository,
        revision=spec.revision,
        adapter=spec.adapter,
        worker_sha256=WORKER,
        checkpoint_sha256=spec.files[spec.checkpoint],
        environment_sha256=LOCK,
        packages_sha256=PACKAGES,
        max_input_seconds=LIMIT,
        peak_memory_mib=value["peak_memory_mib"],
        source=FIXTURE,
        profile=profile(root, variant),
        question=QUESTION,
        exit_code=0,
        files=files,
        output=value,
    )


def deployment(root, report, receipt_hash):
    variant = report["variant"]
    spec = recipe(variant)
    e = base(root, variant)
    files = {**report["files"], e["receipt"]: receipt_hash}
    components = [
        dict(
            id=spec.repository,
            revision=spec.revision,
            sha256=spec.files[spec.checkpoint],
        )
    ]
    components.extend(
        dict(id=spec.repository + "/" + k, revision=spec.revision, sha256=v)
        for k, v in spec.files.items()
        if k.startswith("think/")
    )
    manifest = dict(
        contract="earworm/model-deployment/v2",
        id=spec.adapter,
        owner="oida",
        adapter=spec.adapter,
        capabilities=[spec.task],
        components=components,
        runtime_revision=WORKER,
        license_review=files[e["license"]],
        validation_receipt=receipt_hash,
        enabled=True,
        provisioned=True,
        max_input_seconds=LIMIT,
        max_output_seconds=0,
        measured_peak_memory_mib=report["peak_memory_mib"],
        profile=profile(root, variant),
    )
    return dict(
        **e, files=files, manifest=manifest, measurement=report["output"]["measurement"]
    )


def verify(entry, report, digest):
    path = Path(entry["receipt"]).resolve(strict=True)
    root = path.parent
    variant = entry["variant"]
    expected = receipt(root, bindings(root, digest, variant), report["output"], variant)
    canonical = deployment(root, expected, digest(path))
    if report != expected or any(entry[k] != v for k, v in canonical.items()):
        raise ValueError("Deployment does not match the validated runtime")


def probe(owner, root, variant="omni"):
    """Run exactly one reviewed local probe without admitting it first."""
    import soundfile as sf
    from oida.operation_control import checkpoint

    spec = recipe(variant)
    path = root / FIXTURE
    duration = sf.info(path).duration
    if duration != LIMIT:
        raise ValueError("Wrong validation duration")
    digest = owner._hash_cache.digest
    files = bindings(root, digest, variant)
    entry = dict(
        **base(root, variant),
        _probe=True,
        manifest=dict(
            id=spec.adapter, profile=profile(root, variant), measured_peak_memory_mib=0
        ),
    )
    entry["request_options"] = deep.options(spec.task, entry, {"question": QUESTION})
    value = owner._invoke_worker(path, spec.task, entry, duration)
    checkpoint()
    if files != bindings(root, digest, variant):
        raise ValueError("Runtime changed during validation")
    return receipt(root, files, value, variant)
