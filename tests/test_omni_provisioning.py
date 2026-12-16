"""Offline contract checks. No worker, model or network required."""

import hashlib
import json
import sys

import pytest

from oida.specialists import deep, omni
from oida.specialists.deep_worker import generation_budget
from oida.specialists.runtime import Specialists, worker_path


def observation(variant="omni"):
    spec = omni.recipe(variant)
    return dict(
        source_sha256=omni.SOURCE,
        view_sha256=omni.VIEW,
        duration_seconds=60,
        sample_rate_hz=16000,
        transformations=["mono", "resample_16000"],
        peak_memory_mib=800,
        wall_seconds=40.5,
        measurement=dict(
            deployment=spec.adapter,
            variant=variant,
            dtype="torch.bfloat16",
            model_class=spec.model_class,
            output="text",
            generation=dict(
                input_tokens=1540,
                context_tokens=32768,
                token_budget=generation_budget(variant, 60),
                generated_tokens=15,
                discarded_steps=0,
                stop="eos",
                feature_frames=[3000, 3000],
            ),
            adapter_tensors=392 if variant == "think" else 0,
            non_lora_tensors=1 if variant == "think" else 0,
            device_memory=dict(
                method="torch.mps.driver_allocated_memory",
                stage_max_bytes={
                    key: 2**30
                    for key in (
                        "before_load",
                        "base",
                        "loaded",
                        "prefill",
                        "decode",
                        "end",
                    )
                },
                peak_mib=1024,
                available_before_bytes=25 * 2**30,
                recommended_bytes=25 * 2**30,
                logits_samples=15,
                cache_releases=0,
            ),
        ),
        result=dict(
            text="Example",
            mock=False,
            status="hypotheses",
            windows=[dict(start_seconds=i, end_seconds=i + 30) for i in (0, 30)],
        ),
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"source_sha256": "bad"},
        {"view_sha256": "bad"},
        {"duration_seconds": 59},
        {"sample_rate_hz": 48000},
        {"transformations": []},
        {"wall_seconds": 901},
        {"wall_seconds": float("nan")},
        {"peak_memory_mib": False},
        {"peak_memory_mib": 0},
        {"peak_memory_mib": float("inf")},
        {"extra": "x" * 262145},
    ],
)
def test_reject_wrong_measurement(patch):
    with pytest.raises(ValueError):
        omni.validate_output({**observation(), **patch})


@pytest.mark.parametrize(
    "patch",
    [
        {"mock": True},
        {"windows": []},
        {"status": "failed"},
        {"text": ""},
        {"text": "a" * 4097},
    ],
)
def test_reject_wrong_result(patch):
    value = observation()
    value["result"].update(patch)
    with pytest.raises(ValueError):
        omni.validate_output(value)


def test_pins_and_opt_in(tmp_path, monkeypatch):
    assert (
        hashlib.sha256(worker_path("omni_3b").read_bytes()).hexdigest() == omni.WORKER
    )
    monkeypatch.setenv("OIDA_DEEP_MOCK", "1")
    monkeypatch.setenv("OIDA_DEEP_CONFIG", str(tmp_path / "absent"))
    owner = Specialists(isolated=True)
    assert not owner.entries and not owner.errors
    assert Specialists().entries
    monkeypatch.delenv("OIDA_RESEARCH_PROFILE", raising=False)
    with pytest.raises(ValueError, match="research"):
        omni.bindings(tmp_path, None)
    e = omni.base(tmp_path)
    e["manifest"] = dict(
        profile={**omni.profile(tmp_path), "commercial_ok": True},
        max_input_seconds=60,
        adapter=omni.ADAPTER,
        id=omni.ADAPTER,
    )
    with pytest.raises(ValueError, match="Research"):
        deep.verify(e)


def test_model_members(tmp_path, monkeypatch):
    monkeypatch.setattr(omni, "MODEL", {omni.INDEX: "a", "a.safetensors": "b"})
    index = tmp_path / omni.INDEX
    index.write_text(json.dumps({"weight_map": {"tensor": "a.safetensors"}}))
    with pytest.raises(ValueError):
        omni.model_files(tmp_path)
    (tmp_path / "a.safetensors").touch()
    assert len(omni.model_files(tmp_path)) == 2
    index.write_text(json.dumps({"weight_map": {"tensor": "../a.safetensors"}}))
    with pytest.raises(ValueError):
        omni.model_files(tmp_path)
    (tmp_path / "adapter").touch()
    with pytest.raises(ValueError):
        omni.model_files(tmp_path)


def test_runtime_payload(tmp_path):
    def digest(p):
        return hashlib.sha256(p.read_bytes()).hexdigest()

    module = tmp_path / "model.py"
    module.write_text("v1")
    a = omni.package_digest(tmp_path, digest)
    module.write_text("v2")
    b = omni.package_digest(tmp_path, digest)
    assert a != b
    (tmp_path / "other.pth").touch()
    assert b != omni.package_digest(tmp_path, digest)
    (tmp_path / "alias").symlink_to(module)
    with pytest.raises(ValueError):
        omni.package_digest(tmp_path, digest)


@pytest.mark.parametrize(
    "change", ["profile", "python", "revision", "receipt", "grant", "repository"]
)
def test_receipt_reconstruction(change, tmp_path, monkeypatch):
    review = str(tmp_path / "license-review.json")
    files = {review: "review"}
    monkeypatch.setattr(omni, "bindings", lambda *_: files)
    path = tmp_path / "validation.json"
    path.touch()
    report = omni.receipt(tmp_path, files, observation())
    entry = omni.deployment(tmp_path, report, "sha")
    omni.verify(entry, report, lambda _: "sha")
    if change == "profile":
        entry["manifest"]["profile"]["commercial_ok"] = True
    elif change == "revision":
        entry["manifest"]["components"][0]["revision"] = "bad"
    elif change == "receipt":
        report["exit_code"] = 1
    elif change == "grant":
        entry["manifest"]["profile"]["gated_hf"] = True
    else:
        entry[change] = "wrong"
    with pytest.raises(ValueError):
        omni.verify(entry, report, lambda _: "sha")


def test_failure_releases_queue(tmp_path, monkeypatch):
    owner = Specialists(isolated=True)
    path = tmp_path / "input"
    path.touch()
    entry = dict(
        python=sys.executable,
        repository=omni.REPO,
        checkpoint=str(path),
        request_options={},
        manifest=dict(id=omni.ADAPTER, measured_peak_memory_mib=100),
    )

    def fail(*args, **kwargs):
        raise OSError("worker launch failed")

    monkeypatch.setattr("subprocess.Popen", fail)
    with pytest.raises(OSError, match="launch failed"):
        owner._invoke_worker(path, omni.TASK, entry, 60)
    assert owner.slot.acquire(blocking=False)
    assert all(owner.waiters.acquire(blocking=False) for _ in range(4))
    with pytest.raises(RuntimeError, match="queue full"):
        owner._invoke_worker(path, omni.TASK, entry, 60)


@pytest.mark.parametrize("variant", ["standard", "think", "music", "omni"])
def test_reject_cross_variant_measurements(variant):
    v = observation(variant)
    omni.check_measurement(variant, v)
    data = v["measurement"]
    for k, wrong in [
        ("deployment", "unreviewed"),
        ("output", "audio"),
        ("dtype", "torch.float32"),
        ("adapter_tensors", 1),
    ]:
        with pytest.raises(ValueError):
            omni.check_measurement(variant, {**v, "measurement": {**data, k: wrong}})
    for k, wrong in [
        ("logits_samples", 0),
        ("peak_mib", 0),
        ("stage_max_bytes", {}),
        ("available_before_bytes", 4096),
    ]:
        with pytest.raises(ValueError):
            omni.check_measurement(
                variant,
                {
                    **v,
                    "measurement": {
                        **data,
                        "device_memory": {**data["device_memory"], k: wrong},
                    },
                },
            )


def test_two_independent_flavors_and_no_substitution(tmp_path, monkeypatch):
    from oida.specialists import runtime
    from akousma.resource_admission import admission_status

    monkeypatch.setenv("OIDA_RESEARCH_PROFILE", omni.PROFILE)
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path / "leases"))
    rows = []
    for variant in ("think", "standard"):
        root = tmp_path / variant
        report = omni.receipt(
            root,
            {str(root / "license-review.json"): "a" * 64},
            observation(variant),
            variant,
        )
        rows.append(omni.deployment(root, report, "b" * 64))
    p = tmp_path / "selection.json"

    def load(items):
        p.write_text(json.dumps({"deployments": items}))
        return Specialists(p, isolated=True)

    # Exercise the real registry and selector without loading weights.
    monkeypatch.setattr(
        runtime.Specialists,
        "verify",
        lambda _, e: (
            [] if e["adapter"] == e["manifest"]["id"] else ["adapter mismatch"]
        ),
    )
    task = "audio_flamingo"
    both = load(rows)
    assert not both.errors
    assert both._entry_for(task)["variant"] == "standard"
    assert both._entry_for(task, deep.THINK)["variant"] == "think"
    assert both._entry_for(task, "invalid") is None
    assert load(rows[:1])._entry_for(task) is None
    assert load(rows[1:])._entry_for(task, deep.THINK) is None
    with pytest.raises(ValueError):
        both.registry.require(deep.THINK, task, 60.001)
    options = next(x for x in both.options(admission_status()) if x["id"] == task)
    assert not options["variants"]
    assert [r["default"] for r in options["deployments"]] == [False, True]
    assert [r["capability"]["identity"]["variant"] for r in options["deployments"]] == [
        "think",
        "standard",
    ]
    assert (
        options["deployments"][0]["capability"]["resources"]["device_peak_mib"] == 1024
    )
    refused = load([{**rows[0], "adapter": "audio-flamingo-3"}, rows[1]])
    assert refused._entry_for(task)["variant"] == "standard"
    assert refused._entry_for(task, deep.THINK) is None


@pytest.mark.parametrize(
    "omitted",
    [
        "adapter_config.json",
        "config.json",
        "adapter_model.safetensors",
        "non_lora_trainables.bin",
    ],
)
def test_think_bundle_is_indivisible(tmp_path, omitted):
    spec = omni.recipe("think")
    standard = omni.recipe("standard")
    assert spec.revision == standard.revision
    assert set(spec.files) - set(standard.files) == {
        "think/" + k
        for k in (
            "config.json",
            "adapter_model.safetensors",
            "adapter_config.json",
            "non_lora_trainables.bin",
        )
    }
    for name in spec.files:
        p = tmp_path / name
        p.parent.mkdir(exist_ok=True)
        p.touch()
    shards = {k: k for k in standard.files if k.endswith(".safetensors")}
    (tmp_path / spec.checkpoint).write_text(json.dumps({"weight_map": shards}))
    (tmp_path / "think/adapter_config.json").write_text(
        json.dumps(dict(base_model_name_or_path=spec.repository, peft_type="LORA"))
    )
    assert omni.model_files(tmp_path, "think")
    (tmp_path / "think" / omitted).unlink()
    with pytest.raises(ValueError):
        omni.model_files(tmp_path, "think")


def test_precision_and_headroom():
    from oida.specialists.deep_worker import MetalSamples, move_inputs
    from types import SimpleNamespace

    class Tensor:
        def __init__(self, dtype):
            self.dtype = dtype

        def is_floating_point(self):
            return self.dtype == "float"

        def to(self, device, dtype):
            return device, dtype

    inputs = {k: Tensor(k) for k in ["float", "long", "bool"]}
    moved = move_inputs(inputs, SimpleNamespace(device="mps", dtype="bfloat16"))
    assert moved == {
        "float": ("mps", "bfloat16"),
        "long": ("mps", "long"),
        "bool": ("mps", "bool"),
    }
    mps = SimpleNamespace(
        driver_allocated_memory=lambda: 2**30, recommended_max_memory=lambda: 24 * 2**30
    )
    for needed, available in [(18, 17), (24, 30)]:
        with pytest.raises(MemoryError):
            MetalSamples(mps, needed, available * 2**30)
    meter = MetalSamples(mps, 18, 20 * 2**30)
    meter.sample("loaded")
    scores = object()
    assert meter(None, scores) is scores
    assert meter(None, scores) is scores
    assert meter.report()["logits_samples"] == 2


@pytest.mark.parametrize("mode", ["cancel", "timeout"])
def test_active_worker_releases_every_reservation(tmp_path, monkeypatch, mode):
    import time
    from types import SimpleNamespace
    from akousma.resource_admission import admission_status
    from oida.specialists import runtime
    from oida.operation_control import Control, OperationCancelled, controlled

    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path / "leases"))
    worker = tmp_path / "slow.py"
    worker.write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr(runtime, "worker_path", lambda *_: worker)
    owner = Specialists(isolated=True)
    real = runtime.subprocess.Popen
    control = Control()
    running = []

    def spawn(*args, **kwargs):
        state = admission_status()
        assert state["busy"] and state["residency"]["models"][0]["active"]
        assert kwargs["env"]["HF_DEACTIVATE_ASYNC_LOAD"] == "1"
        running.append(real(*args, **kwargs))
        if mode == "cancel":
            control.cancel()
        else:
            clock = iter([100, 1001])
            monkeypatch.setattr(
                runtime,
                "time",
                SimpleNamespace(monotonic=lambda: next(clock), sleep=time.sleep),
            )
        return running[0]

    monkeypatch.setattr(runtime.subprocess, "Popen", spawn)
    entry = dict(
        python=sys.executable,
        repository=omni.REPO,
        checkpoint=str(worker),
        request_options={},
        provisioning=omni.CONTRACT,
        manifest=dict(id=omni.ADAPTER, measured_peak_memory_mib=14336),
    )
    with (
        controlled(control),
        pytest.raises(TimeoutError if mode == "timeout" else OperationCancelled),
    ):
        owner._invoke_worker(worker, omni.TASK, entry, 60)
    assert running[0].poll() is not None
    assert owner.slot.acquire(blocking=False)
    assert all(owner.waiters.acquire(blocking=False) for _ in range(4))
    assert (
        not admission_status()["busy"] and not admission_status()["residency"]["models"]
    )


def test_perch_export_and_unqualified_profiles(monkeypatch):
    from oida.specialists.capabilities import describe
    from akousma.resource_admission import admission_status

    opts = describe("bioacoustics", "perch-v2", {}, admission_status())
    assert opts["evidence"]["source"] == "google-research/perch-hoplite"
    assert opts["evidence"]["reviewed_export"] == "cgeorgiaw/Perch"
    assert opts["evidence"]["required_accelerator"] == "cuda"
    assert not opts["state"]["available"]
    monkeypatch.setenv("OIDA_RESEARCH_PROFILE", omni.PROFILE)
    with pytest.raises(ValueError, match="CUDA"):
        deep.verify(
            dict(
                task="bioacoustics",
                repository=deep.PROFILES["bioacoustics"][2],
                manifest=dict(
                    adapter="perch-v2",
                    max_input_seconds=60,
                    components=[{"id": deep.PERCH_EXPORT}],
                    profile=dict(
                        repo_or_package=deep.PROFILES["bioacoustics"][2],
                        category="understanding",
                        commercial_ok=True,
                    ),
                ),
            )
        )
    with pytest.raises(ValueError, match="7B"):
        deep.verify(dict(task="omni_7b", manifest={}))
    for variant in ["perch", "omni_7b", "mellow"]:
        with pytest.raises(ValueError):
            omni.recipe(variant)


def test_visual_consent_for_real_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("OIDA_VISUAL_ROOT", str(tmp_path))
    image = tmp_path / "frame.png"
    image.write_bytes(b"fixture")
    visual = dict(
        path=str(image),
        consent=False,
        kind="image",
        sha256=hashlib.sha256(b"fixture").hexdigest(),
    )
    entry = dict(**omni.base(tmp_path), manifest={"profile": omni.profile(tmp_path)})
    with pytest.raises(ValueError):
        deep.options(omni.TASK, entry, {"visual": visual})
    visual["consent"] = True
    opts = deep.options(omni.TASK, entry, dict(visual=visual, variant="think"))
    assert opts["variant"] == "omni" and not opts["mock"]
    image.write_bytes(b"replaced")
    with pytest.raises(ValueError, match="changed"):
        deep.stage_visual(opts, tmp_path)


def test_deferred_end_step_and_generation_limits():
    value = observation("music")
    generation = value["measurement"]["generation"]
    generation.update(generated_tokens=14, discarded_steps=1)
    omni.check_measurement("music", value)
    for change in (
        {"discarded_steps": 0},
        {"discarded_steps": 2},
        {"generated_tokens": 13},
        {"stop": "budget"},
        {"context_tokens": 1200},
        {"feature_frames": [3000]},
        {"token_budget": 384},
    ):
        with pytest.raises(ValueError):
            omni.check_measurement(
                "music",
                {
                    **value,
                    "measurement": {
                        **value["measurement"],
                        "generation": {**generation, **change},
                    },
                },
            )
