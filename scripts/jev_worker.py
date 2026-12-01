"""Serve audio decisions from Qwen-Audio-3.1-Jev-Tiny on this computer, for Oída.

Run it with the interpreter of the environment that holds the Jev SDK (`qwen_audio_jev`, MIT) and its
pinned Transformers, never Oída's own:

    <jev python> scripts/jev_worker.py --checkpoint /abs/qwen-audio-3.1-jev-tiny --port 5196 \
        --allow-root /abs/oida/data

It loads the model once, on the Mac's GPU (MPS) when there is one, and answers one request at a
time on 127.0.0.1:

- ``GET /health``: the model, its device and whether it is ready.
- ``POST /decide``: ``{"audio": "/abs/file.wav", "questions": [{"id", "task", "question",
  "criteria"}]}`` → ``{"model", "device", "answers": {id: {...}}, "ms"}``. A task is ``choice``
  (2–64 candidates), ``noul`` (a probability that a proposition is true) or ``score`` (2–10
  ordered levels). At most four questions and one audio file a request.

The weights are CC BY-NC-SA 4.0: they are named here, never copied into Oída or shipped with it.
The file must sit under an allowed root; nothing is written, and nothing leaves this computer.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MODEL = "qwen-audio-3.1-jev-tiny"
MAX_QUESTIONS = 4
MAX_BODY = 64 * 1024
MAX_AUDIO_BYTES = 64 * 1024 * 1024
TASKS = {"choice": (2, 64), "noul": (2, 2), "score": (2, 10)}


def checked_request(value, roots: list[Path]) -> tuple[Path, list[dict]]:
    """The audio file and the questions of a request, or ValueError saying what is wrong."""
    if not isinstance(value, dict) or set(value) - {"audio", "questions"}:
        raise ValueError("A request holds audio and questions only")
    raw = str(value.get("audio") or "")
    if not os.path.isabs(raw):
        raise ValueError("audio must be an absolute path")
    # Links are followed first, then the real path must lie under an allowed root.
    full = os.path.realpath(raw)
    allowed = [os.path.realpath(str(root)) + os.sep for root in roots]
    prefix = next((root for root in allowed if full.startswith(root)), None)
    if prefix is None or not full.startswith(prefix):
        raise ValueError("audio is outside the allowed roots")
    if not os.path.isfile(full) or os.path.getsize(full) > MAX_AUDIO_BYTES:
        raise ValueError("audio must be an existing file of at most 64 MiB")
    resolved = Path(full)
    questions = value.get("questions")
    if not isinstance(questions, list) or not 1 <= len(questions) <= MAX_QUESTIONS:
        raise ValueError(f"one to {MAX_QUESTIONS} questions")
    seen = set()
    for q in questions:
        if not isinstance(q, dict) or set(q) - {"id", "task", "question", "criteria"}:
            raise ValueError("a question holds id, task, question and criteria")
        if not isinstance(q.get("id"), str) or not q["id"] or q["id"] in seen:
            raise ValueError("each question needs a distinct id")
        seen.add(q["id"])
        if q.get("task") not in TASKS:
            raise ValueError("task: choice, noul or score")
        if not isinstance(q.get("question"), str) or not 1 <= len(q["question"]) <= 500:
            raise ValueError("question: 1 to 500 characters")
        criteria = q.get("criteria")
        low, high = TASKS[q["task"]]
        size = len(criteria) if isinstance(criteria, (dict, list)) else 0
        if not low <= size <= high:
            raise ValueError(f"{q['task']}: {low} to {high} criteria")
    return resolved, questions


class Jev:
    def __init__(self, checkpoint: Path):
        import torch
        from qwen_audio_jev.hf import JevForAudioDecision
        from qwen_audio_jev.hf.processing_jev import JevProcessor

        self.torch = torch
        self.device = "mps" if torch.backends.mps.is_available() else "cpu"
        self.processor = JevProcessor.from_pretrained(checkpoint)
        # The SDK loads for CUDA or the CPU only; it is loaded on the CPU and moved to the GPU.
        model = JevForAudioDecision.from_pretrained(
            checkpoint, dtype=torch.bfloat16, device_map={"": "cpu"}, local_files_only=True,
            attn_implementation="sdpa",
        )  # fmt: skip
        self.model = model.to(self.device) if self.device != "cpu" else model
        self.lock = threading.Lock()

    def decide(self, audio: Path, questions: list[dict]) -> dict:
        answers = {}
        started = time.perf_counter()
        with self.lock:
            for q in questions:
                request = dict(task=q["task"], question_id=q["id"], question=q["question"],
                               criteria=q["criteria"], audio=[str(audio)], audio_roles=["input"])  # fmt: skip
                inputs = self.processor(request)
                with self.torch.inference_mode():
                    out = self.model(**inputs.to(self.device))
                keys = list(q["criteria"]) if isinstance(q["criteria"], dict) else list(q["criteria"])
                if q["task"] == "noul":
                    answers[q["id"]] = {"type": "noul", "noul": round(out.noul_logits[0].float().sigmoid().item(), 4)}
                else:
                    logits = out.choice_logits if q["task"] == "choice" else out.score_logits
                    probabilities = logits[0, : len(keys)].float().softmax(-1).tolist()
                    answer = {"type": q["task"], "probabilities": {k: round(p, 4) for k, p in zip(keys, probabilities)}}
                    if q["task"] == "choice":
                        answer["choice"] = keys[max(range(len(keys)), key=probabilities.__getitem__)]
                    else:
                        answer["score"] = round(sum(i * p for i, p in enumerate(probabilities)), 4)
                    answers[q["id"]] = answer
        return {"model": MODEL, "device": self.device, "answers": answers,
                "ms": round(1000 * (time.perf_counter() - started))}  # fmt: skip


def serve(jev, roots: list[Path], port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, value: dict):
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/health":
                return self._send(404, {"error": "not found"})
            self._send(200, {"model": MODEL, "device": jev.device, "ready": True})

        def do_POST(self):
            if self.path != "/decide":
                return self._send(404, {"error": "not found"})
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY:
                return self._send(413, {"error": "a request is at most 64 KiB"})
            try:
                audio, questions = checked_request(json.loads(self.rfile.read(length)), roots)
            except (ValueError, json.JSONDecodeError) as exc:
                return self._send(422, {"error": str(exc)[:300]})
            try:
                self._send(200, jev.decide(audio, questions))
            except Exception as exc:  # the model could not decide this file; say so, keep serving
                self._send(503, {"error": type(exc).__name__ + ": " + str(exc)[:300]})

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--port", type=int, default=5196)
    parser.add_argument("--allow-root", action="append", type=Path, required=True)
    args = parser.parse_args(argv)
    roots = [r.resolve() for r in args.allow_root]
    if not args.checkpoint.is_absolute() or not args.checkpoint.is_dir():
        parser.error("--checkpoint must be an existing absolute directory")
    if any(not r.is_absolute() for r in args.allow_root):
        parser.error("--allow-root must be absolute")
    server = serve(Jev(args.checkpoint), roots, args.port)
    print(json.dumps({"status": "JEV_READY", "model": MODEL, "port": args.port}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
