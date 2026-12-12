"""One offline specialist pass. Heavy imports belong only to this process."""

import hashlib
import json
import math
from pathlib import Path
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


def interpret(req, samples, rate, mock):
    opts = req["options"]
    rows = [
        dict(start_seconds=a, end_seconds=b)
        for a, b, _ in windows(samples, rate, 30, 30)
    ]
    if mock or not np.any(samples):
        return rows, ""
    import torch
    from transformers import AutoProcessor

    repo = Path(req["checkpoint"]).parent
    processor = AutoProcessor.from_pretrained(repo, local_files_only=True)
    prompt = (
        opts.get("question")
        or "Describe the audible evidence and uncertainty for this interval."
    )
    prompt += " Return a short answer with time references. Omit internal reasoning."
    audio = Path("view.wav").resolve()
    sf.write(audio, samples, rate, subtype="FLOAT")
    content = [dict(type="audio", path=str(audio)), dict(type="text", text=prompt)]
    omni = req["task"].startswith("omni_")
    if omni:
        from transformers import Qwen2_5OmniForConditionalGeneration as Model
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
    model = (
        Model.from_pretrained(repo, local_files_only=True, torch_dtype="auto")
        .to(opts["device"])
        .eval()
    )
    with torch.inference_mode():
        seq = model.generate(
            **inputs.to(model.device),
            **(
                dict(
                    return_audio=False,
                    thinker_max_new_tokens=384,
                    thinker_do_sample=False,
                )
                if omni
                else dict(max_new_tokens=384, do_sample=False)
            ),
        )
    if isinstance(seq, tuple):
        seq = seq[0]
    text = processor.batch_decode(
        seq[:, inputs.input_ids.shape[1] :], skip_special_tokens=True
    )[0]
    if "<think>" in text and "</think>" not in text:
        raise ValueError("Incomplete answer")
    return rows, text.split("</think>")[-1].strip()[:4096]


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
    if bio:
        rows = ecology(samples, req, mock)
        text = ""
    else:
        rows, text = interpret(req, samples, rate, mock)
    rows[-1]["end_seconds"] = info.duration
    result = dict(
        status="hypotheses"
        if text or any(r.get("taxa") for r in rows)
        else "undetermined",
        windows=rows,
        text=text,
        mock=mock,
    )
    if req["options"].get("visual"):
        result["visual_sha256"] = req["options"]["visual"]["sha256"]
    with path.open("rb") as stream:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
    return dict(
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
