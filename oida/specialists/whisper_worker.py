"""Local multilingual Whisper worker. A translation is a separate hypothesis."""
import hashlib
import json
from pathlib import Path
import sys


def transcript(output, duration, task):
    spans = []
    previous = 0.0
    for segment in output.get("segments", ()):
        start = max(previous, float(segment["start"]))
        end = min(duration, float(segment["end"]))
        text = segment["text"].strip()
        if start < end and text and segment.get("no_speech_prob", 0) < 0.6:
            spans.append(dict(start_seconds=start, end_seconds=end, text=text))
            previous = end
    source = output.get("language") if spans else None
    return dict(task=task, source_language=source,
                target_language="en" if task == "translate" else source,
                status="hypotheses" if spans else "undetermined", spans=spans,
                text=" ".join(s["text"] for s in spans))


def run(request):
    import numpy as np
    import whisper

    checkpoint = Path(request["checkpoint"]).resolve(strict=True)
    model_id = request["repository"].removeprefix("openai/whisper-")
    if model_id not in ("small", "medium"):
        raise ValueError("Only multilingual small or medium is admitted")
    with checkpoint.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != whisper._MODELS[model_id].split("/")[-2]:
            raise ValueError("Checkpoint differs from the pinned multilingual model")
    path = Path(request["path"])
    options = request["options"]
    task = options.get("task", "transcribe")
    if task not in {"transcribe", "translate"} or options.get("alignment"):
        raise ValueError("Select transcription or translation with segment timing")
    samples = whisper.load_audio(str(path))
    if not samples.size or not np.isfinite(samples).all():
        raise ValueError("Invalid audio")
    duration = len(samples) / 16000
    output = {}
    if np.max(np.abs(samples)) > 1e-5:
        model = whisper.load_model(str(checkpoint), device="cpu")
        output = model.transcribe(samples, language=options.get("language"), task=task,
                                  fp16=False, temperature=0, condition_on_previous_text=False)
    return dict(source_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                view_sha256=hashlib.sha256(samples.tobytes()).hexdigest(), sample_rate_hz=16000,
                duration_seconds=duration, transformations=["mono", "resample_16000"],
                result=transcript(output, duration, task),
                limitations=["Machine speech hypothesis with approximate segment boundaries"])


if __name__ == "__main__":
    Path(sys.argv[2]).write_text(json.dumps(run(json.loads(Path(sys.argv[1]).read_text()))))
