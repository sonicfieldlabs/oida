"""One offline specialist pass. Heavy imports belong only to this process."""

import hashlib
import json
import math
from pathlib import Path
import re
import resource
import subprocess
import sys

import numpy as np
import soundfile as sf


def windows(samples, rate, size, hop):
    width, step = round(size * rate), round(hop * rate)
    for start in range(0, len(samples), step):
        end = min(start + width, len(samples))
        yield start / rate, end / rate, samples[start:end]
        if end == len(samples):
            break


def ecology(samples, req, mock):
    opts = req["options"]
    if not mock:
        import tensorflow as tf

        model = tf.saved_model.load(str(Path(req["checkpoint"]).parent))
        infer = model.signatures[opts.get("signature", "serving_default")]
        labels = Path(opts["labels"]).read_text().splitlines()
    rows = []
    for start, end, wave in windows(samples, 32000, 5, opts["hop"]):
        row = dict(start_seconds=start, end_seconds=end, taxa=[], status="undetermined")
        rows.append(row)
        if mock or not np.any(wave) or len(wave) < 32000:
            continue
        padded = np.pad(wave, (0, 160000 - len(wave)))
        result = infer(
            **{opts.get("input_key", "inputs"): tf.constant(padded[None, :])}
        )

        def tensor(key):
            data = np.asarray(result[opts["outputs"][key]])[0]
            if not np.isfinite(data).all():
                raise ValueError("Invalid Perch tensor")
            return data

        logits = tensor("logits").reshape(-1)
        embedding = tensor("embedding").reshape(-1)
        if len(labels) != len(logits) or len(embedding) != 1536:
            raise ValueError("Perch export and label map differ")
        row["taxa"] = [
            dict(label=labels[i], logit=float(logits[i]))
            for i in np.argsort(-logits)[:5]
            if logits[i] >= opts["threshold"]
        ]
        if row["taxa"]:
            row["status"] = "hypotheses"
        if opts["vectors"]:
            row["embedding"] = embedding.tolist()
        if opts["spatial"]:
            grid = tensor("spatial")
            if grid.ndim != 3 or grid.shape[-1] != 1536 or grid.size > 24576:
                raise ValueError("Unsupported spatial embedding")
            row.update(spatial_shape=list(grid.shape), spatial=grid.tolist())
    return rows


def move_inputs(inputs, model):
    # IDs, grids and masks retain their original integer or boolean dtype.
    return {
        k: v.to(
            device=model.device, dtype=model.dtype if v.is_floating_point() else v.dtype
        )
        for k, v in inputs.items()
    }


def apple_headroom():
    """Estimate reclaimable memory without counting inactive file pages twice."""
    import os
    import psutil

    pressure = subprocess.check_output(
        ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"], text=True
    ).strip()
    if pressure != "1":
        raise MemoryError("System memory pressure before model load")
    stats = subprocess.check_output(["/usr/bin/vm_stat"], text=True)
    pages = {
        k: int(v.strip().rstrip("."))
        for k, v in (
            line.split(":", 1) for line in stats.splitlines()[1:] if ":" in line
        )
        if k in {"Pages free", "File-backed pages"}
    }
    # psutil counts inactive pages, including only part of the filesystem cache.
    reclaimable = (pages["Pages free"] + pages["File-backed pages"]) * os.sysconf(
        "SC_PAGE_SIZE"
    )
    return max(psutil.virtual_memory().available, reclaimable)


class MetalSamples:
    """Point samples at load boundaries and the first and subsequent logits."""

    def __init__(self, mps, required_gib, available):
        self.mps = mps
        self.peaks = {}
        self.steps = 0
        self.releases = 0
        self.available = available
        self.ceiling = mps.recommended_max_memory()
        self.sample("before_load")
        if (
            min(available, self.ceiling - self.peaks["before_load"])
            < required_gib * 2**30
        ):
            raise MemoryError("Insufficient unified memory headroom before model load")

    def sample(self, stage):
        current = self.mps.driver_allocated_memory()
        self.peaks[stage] = max(self.peaks.get(stage, 0), current)
        return current

    def __call__(self, input_ids, scores):
        used = self.sample("decode" if self.steps else "prefill")
        self.steps += 1
        if used > self.peaks["loaded"] + 2 * 2**30:
            self.mps.empty_cache()
            self.releases += 1
        return scores

    def report(self):
        self.sample("end")
        return dict(
            method="torch.mps.driver_allocated_memory",
            stage_max_bytes=self.peaks,
            peak_mib=math.ceil(max(self.peaks.values()) / 2**20),
            available_before_bytes=self.available,
            recommended_bytes=self.ceiling,
            logits_samples=self.steps,
            cache_releases=self.releases,
        )


def apply_think(model, repo, torch):
    """Translate the reviewed pre-v5 language-model prefix and load every tensor."""
    from peft import LoraConfig, get_peft_model
    from safetensors.torch import load_file

    folder = repo / "think"
    config = LoraConfig.from_pretrained(str(folder), local_files_only=True)
    if config.base_model_name_or_path != "nvidia/audio-flamingo-3-hf":
        raise ValueError("Adapter belongs to a different base")
    extra = torch.load(
        folder / "non_lora_trainables.bin", map_location="cpu", weights_only=True
    )
    if set(extra) != {"language_model.model.embed_tokens.weight"}:
        raise ValueError("Unexpected non-LoRA trainables")
    model.model.language_model.embed_tokens.load_state_dict(
        {"weight": extra.popitem()[1]}, strict=True
    )

    # v5 uses model.language_model.layers. Restrict short MLP and o_proj
    # targets to this tower, excluding identically named audio layers.
    weights = load_file(str(folder / "adapter_model.safetensors"), device="cpu")
    mapped = {}
    targets = set()
    for key, value in weights.items():
        prefix = "base_model.model.language_model.model."
        if not key.startswith(prefix):
            raise ValueError("Unexpected adapter prefix")
        layer, side = key[len(prefix) :].rsplit(".lora_", 1)
        if side not in {"A.weight", "B.weight"} or not any(
            ("model." + layer).endswith("." + t) or "model." + layer == t
            for t in config.target_modules
        ):
            raise ValueError("Unreviewed adapter target")
        target = "model.language_model." + layer
        targets.add(target)
        mapped[f"base_model.model.{target}.lora_{side[0]}.default.weight"] = value
    if len(targets) != 196 or len(mapped) != 392:
        raise ValueError("Incomplete Think adapter")
    config.target_modules = targets
    wrapped = get_peft_model(model, config, autocast_adapter_dtype=False)
    if {n for n, _ in wrapped.named_parameters() if ".lora_" in n} != set(mapped):
        raise ValueError("Adapter layers differ from the runtime")
    result = wrapped.load_state_dict(mapped, strict=False)
    if result.unexpected_keys or any(".lora_" in k for k in result.missing_keys):
        raise ValueError("Unloaded adapter weights")
    return wrapped


def generation_budget(variant, duration):
    # Leave room for one complete short answer even for sub-second views.
    ceiling, rate = {
        "standard": (224, 3),
        "think": (288, 4),
        "music": (256, 4),
        "omni": (208, 3),
    }[variant]
    return min(ceiling, 48 + math.ceil(rate * duration))


class StopLoop:
    """Require three identical token blocks, including any time references."""

    def __init__(self, prompt_size):
        self.prompt_size = prompt_size
        self.repeated = False

    def __call__(self, input_ids, scores, **kwargs):
        n = input_ids.shape[1] - self.prompt_size
        if n >= 24 and not self.repeated:
            tail = input_ids[0, -min(n, 96) :].tolist()
            self.repeated = any(
                tail[-3 * k :] == tail[-k:] * 3 for k in range(8, len(tail) // 3 + 1)
            )
        return self.repeated


def permitted_answer(text):
    """Discard scratch work before it can enter a worker file or receipt."""
    closing = re.compile(r"<\s*/\s*(?:think(?:ing)?|analysis|reasoning)\s*>", re.I)
    final = closing.split(text)[-1].strip()
    if re.search(
        r"<\s*/?\s*(?:think|analysis|reason|scratchpad|reflection)|\b(?:analysis|reasoning|thinking|scratchpad|internal monologue|chain of thought)\s*:",
        final,
        re.I,
    ):
        return ""
    return final


def empty_music_window(task, samples):
    # Pinned Music front end: 30 s windows at 16 kHz, 160-sample hop.
    # One or two valid frames produce no token after stride-2 convolution
    # and pair pooling. A zero-token row cannot be assigned a timestamp.
    return task == "music_flamingo" and 0 < samples % 480000 <= 320


def interpret(req, samples, rate, mock):
    opts = req["options"]
    rows = [
        dict(start_seconds=a, end_seconds=b)
        for a, b, _ in windows(samples, rate, 30, 30)
    ]
    if mock or not np.any(samples) or empty_music_window(req["task"], len(samples)):
        return rows, "", None
    import torch
    from transformers import AutoProcessor

    repo = Path(req["checkpoint"]).parent
    processor = AutoProcessor.from_pretrained(repo, local_files_only=True)
    prompt = (
        opts.get("question")
        or "Describe the audible evidence and uncertainty for this interval."
    )
    duration = len(samples) / rate
    prompt += (
        f" The clip lasts {duration:.6f} seconds. Give at most {min(6, math.ceil(duration / 10))} short lines."
        " Use [start-end] in seconds from the clip start, then one brief sound description."
        " Group repetitions. Stay within the clip. If unsure say undetermined."
        " Give only the final answer without reasoning."
    )
    audio = Path("view.wav").resolve()
    sf.write(audio, samples, rate, subtype="FLOAT")
    content = [dict(type="audio", path=str(audio)), dict(type="text", text=prompt)]
    omni = req["task"].startswith("omni_")
    if omni:
        from transformers import Qwen2_5OmniThinkerForConditionalGeneration as Model
        from qwen_omni_utils import process_mm_info

        content[0] = dict(type="audio", audio=str(audio))
        if opts.get("visual"):
            kind = opts["visual"]["kind"]
            content.insert(1, {"type": kind, kind: opts["visual"]["path"]})
        chat = [dict(role="user", content=content)]
        audio_data, images, videos = process_mm_info(chat, use_audio_in_video=False)
        inputs = processor(
            text=processor.apply_chat_template(
                chat, add_generation_prompt=True, tokenize=False
            ),
            audio=audio_data,
            images=images,
            videos=videos,
            return_tensors="pt",
            padding=True,
        )
    else:
        if req["task"] == "music_flamingo":
            from transformers import MusicFlamingoForConditionalGeneration as Model
        else:
            from transformers import AudioFlamingo3ForConditionalGeneration as Model
        inputs = processor.apply_chat_template(
            [dict(role="user", content=content)],
            tokenize=True,
            add_generation_prompt=True,
            return_dict=True,
            return_tensors="pt",
        )
    from transformers import LogitsProcessorList, StoppingCriteriaList

    prompt_size = inputs.input_ids.shape[1]
    loop = StopLoop(prompt_size)
    budget = generation_budget(opts["variant"], duration)
    mask = inputs.get("input_features_mask")
    frames = mask.sum(-1).tolist() if mask is not None else None
    if not omni and (
        not frames
        or sum(frames)
        < math.floor(len(samples) / processor.feature_extractor.hop_length)
    ):
        raise ValueError("Processor truncated the acoustic view")

    think = opts["variant"] == "think"
    identities = {
        "standard": (
            "audio_flamingo",
            "audio-flamingo-3",
            "nvidia/audio-flamingo-3-hf",
        ),
        "think": (
            "audio_flamingo",
            "audio-flamingo-3-think",
            "nvidia/audio-flamingo-3-hf",
        ),
        "music": (
            "music_flamingo",
            "music-flamingo-2601",
            "nvidia/music-flamingo-2601-hf",
        ),
        "omni": ("omni_3b", "qwen25-omni-3b", "Qwen/Qwen2.5-Omni-3B"),
    }
    if identities.get(opts["variant"]) != (
        req["task"],
        req["deployment"],
        req["repository"],
    ):
        raise ValueError("Deployment does not match the worker variant")
    if opts["device"] != "mps" or not torch.backends.mps.is_available():
        raise ValueError("MPS runtime required")
    meter = MetalSamples(
        torch.mps,
        11 if omni else 19 if think else 18,
        apple_headroom(),
    )
    model, info = Model.from_pretrained(
        repo,
        local_files_only=True,
        dtype=torch.bfloat16,
        device_map={"": "mps"},
        output_loading_info=True,
    )
    if info["missing_keys"] or info["mismatched_keys"]:
        raise ValueError("Base weights incomplete")
    meter.sample("base")
    if think:
        model = apply_think(model, repo, torch)
    model.eval()
    if model.dtype != torch.bfloat16 or model.device.type != "mps":
        raise ValueError("Unexpected specialist precision or device")
    # Music's outer max_position_embeddings is an audio parameter.
    # Use the language decoder's positional capacity for the text sequence.
    context = model.config.text_config.max_position_embeddings
    if prompt_size + budget > context:
        raise ValueError("Prompt and answer exceed language context")
    batch = move_inputs(inputs, model)
    torch.mps.empty_cache()
    meter.sample("loaded")
    with torch.inference_mode():
        seq = model.generate(
            **batch,
            max_new_tokens=budget,
            stopping_criteria=StoppingCriteriaList([loop]),
            do_sample=False,
            logits_processor=LogitsProcessorList([meter]),
        )
    if not torch.is_tensor(seq) or seq.ndim != 2 or seq.is_floating_point():
        raise ValueError("Expected text token IDs only")
    generated = seq[:, prompt_size:]
    answer = permitted_answer(
        processor.batch_decode(generated, skip_special_tokens=True)[0]
    )
    count = generated.shape[1]
    eos = model.generation_config.eos_token_id
    ended = generated[0, -1].item() in (eos if isinstance(eos, list) else [eos])
    stop = (
        "eos"
        if ended
        else "loop"
        if loop.repeated
        else "budget"
        if count == budget
        else "other"
    )
    measurement = dict(
        generation=dict(
            input_tokens=prompt_size,
            context_tokens=context,
            token_budget=budget,
            generated_tokens=count,
            # MPS DeferredStopCheck can discard one pending step after EOS.
            discarded_steps=meter.steps - count,
            stop=stop,
            feature_frames=frames,
        ),
        deployment=req["deployment"],
        variant=opts["variant"],
        dtype=str(model.dtype),
        model_class=Model.__name__,
        output="text",
        adapter_tensors=392 if think else 0,
        non_lora_tensors=1 if think else 0,
        device_memory=meter.report(),
    )
    return rows, answer, measurement


def run(req):
    path = Path(req["path"])
    info = sf.info(path)
    bio = req["task"] == "bioacoustics"
    rate = 32000 if bio else 16000
    mock = req["options"].get("mock", False)
    samples = np.frombuffer(
        subprocess.check_output(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(rate),
                "-f",
                "f32le",
                "-",
            ]
        ),
        dtype="<f4",
    )
    if (
        not samples.size
        or not np.isfinite(samples).all()
        or abs(len(samples) / rate - info.duration) > 0.01
    ):
        raise ValueError("Invalid source view")
    measurement = None
    if bio:
        rows = ecology(samples, req, mock)
        text = ""
    else:
        rows, text, measurement = interpret(req, samples, rate, mock)
    rows[-1]["end_seconds"] = info.duration
    result = dict(
        status="hypotheses"
        if text or any(r.get("taxa") for r in rows)
        else "undetermined",
        windows=rows,
        text=text,
        mock=mock,
    )
    if not mock and empty_music_window(req["task"], len(samples)):
        result["abstention"] = "empty_encoder_window"
    if req["options"].get("visual"):
        result["visual_sha256"] = req["options"]["visual"]["sha256"]
    with path.open("rb") as stream:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
    return dict(
        measurement=measurement,
        source_sha256=sha,
        view_sha256=hashlib.sha256(samples).hexdigest(),
        duration_seconds=info.duration,
        sample_rate_hz=rate,
        transformations=["mono", f"resample_{rate}"],
        result=result,
        limitations=[
            "Synthetic contract only" if mock else "Model hypotheses, uncalibrated"
        ],
        peak_memory_mib=math.ceil(
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            / (1048576 if sys.platform == "darwin" else 1024)
        ),
    )


if __name__ == "__main__":

    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo"}:
            raise PermissionError("Offline listening worker")

    sys.addaudithook(offline)
    Path(sys.argv[2]).write_text(
        json.dumps(run(json.loads(Path(sys.argv[1]).read_text())), allow_nan=False)
    )
