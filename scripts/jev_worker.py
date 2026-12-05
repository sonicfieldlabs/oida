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
from contextlib import contextmanager
import gc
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
DEFAULT_IDLE_UNLOAD_SECONDS = 300.0
TASKS = {"choice": (2, 64), "noul": (2, 2), "score": (2, 10)}


def select_device(torch_module) -> str:
    """Prefer CUDA, then Apple Silicon MPS, then CPU."""
    cuda = getattr(torch_module, "cuda", None)
    if cuda is not None and cuda.is_available():
        return "cuda"
    mps = getattr(getattr(torch_module, "backends", None), "mps", None)
    if mps is not None and mps.is_available():
        return "mps"
    return "cpu"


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


@contextmanager
def _cached_audio_encoder(model, torch_module):
    """Reuse audio encoder output across multiple questions for the same audio in one request.

    Qwen-Audio-Jev models expose the Whisper audio encoder as ``audio_tower`` or
    ``audio_encoder`` (directly or on an inner model attribute). Wrapping its
    ``forward`` during a single ``decide()`` call caches the encoder output for
    identical input feature tensors so a 2-4 question request encodes the audio
    once instead of re-encoding it per question.
    """
    encoder = None
    for holder in (model, getattr(model, "model", None)):
        if holder is None:
            continue
        for attr in ("audio_tower", "audio_encoder"):
            candidate = getattr(holder, attr, None)
            if candidate is not None and callable(getattr(candidate, "forward", None)):
                encoder = candidate
                break
        if encoder is not None:
            break
    if encoder is None:
        yield
        return

    original_forward = encoder.forward
    cached_inputs: list[tuple[object, dict[str, object], object]] = []

    def _same_value(a, b) -> bool:
        if a is b:
            return True
        if isinstance(a, torch_module.Tensor) and isinstance(b, torch_module.Tensor):
            return a.shape == b.shape and a.dtype == b.dtype and a.device == b.device and bool(torch_module.equal(a, b))
        try:
            eq = a == b
            return bool(eq)
        except Exception:
            return False

    def _same_call(args_a, kwargs_a, args_b, kwargs_b) -> bool:
        if len(args_a) != len(args_b) or set(kwargs_a) != set(kwargs_b):
            return False
        return all(_same_value(x, y) for x, y in zip(args_a, args_b)) and all(
            _same_value(kwargs_a[k], kwargs_b[k]) for k in kwargs_a
        )

    def cached_forward(*args, **kwargs):
        for prev_args, prev_kwargs, prev_out in cached_inputs:
            if _same_call(args, kwargs, prev_args, prev_kwargs):
                return prev_out
        out = original_forward(*args, **kwargs)
        cached_inputs.append((args, dict(kwargs), out))
        return out

    encoder.forward = cached_forward
    try:
        yield
    finally:
        encoder.forward = original_forward
        cached_inputs.clear()


class Jev:
    def __init__(
        self,
        checkpoint: Path,
        *,
        idle_unload_seconds: float = DEFAULT_IDLE_UNLOAD_SECONDS,
        load_immediately: bool = True,
    ):
        import torch

        self.torch = torch
        self.checkpoint = checkpoint
        self.device = select_device(torch)
        self.processor = None
        self.model = None
        self.loaded = False
        self.lock = threading.Lock()
        self._last_used = time.monotonic()
        self._idle_unload_seconds = max(0.0, float(idle_unload_seconds))
        self._stop_watchdog = threading.Event()
        if load_immediately:
            with self.lock:
                self._ensure_loaded()
        if self._idle_unload_seconds > 0:
            self._watchdog = threading.Thread(
                target=self._idle_loop, name="jev-idle-unload", daemon=True
            )
            self._watchdog.start()

    def _ensure_loaded(self) -> None:
        if self.loaded and self.model is not None and self.processor is not None:
            return
        from qwen_audio_jev.hf import JevForAudioDecision
        from qwen_audio_jev.hf.processing_jev import JevProcessor

        self.processor = JevProcessor.from_pretrained(self.checkpoint, local_files_only=True)
        # Load on CPU and move to the selected accelerator (CUDA / MPS) or stay on CPU.
        load_dtype = self.torch.float32 if self.device == "cpu" else self.torch.bfloat16
        model = JevForAudioDecision.from_pretrained(
            self.checkpoint, dtype=load_dtype, device_map={"": "cpu"}, local_files_only=True,
            attn_implementation="sdpa",
        )  # fmt: skip
        self.model = model.to(self.device) if self.device != "cpu" else model
        self.loaded = True
        self._last_used = time.monotonic()

    def unload_if_idle(self) -> bool:
        """Unload weights only if still idle under the model lock (avoids TOCTOU race)."""
        with self.lock:
            if not self.loaded or (time.monotonic() - self._last_used) < self._idle_unload_seconds:
                return False
            return self._unload_locked()

    def _unload_locked(self) -> bool:
        was_loaded = self.loaded or self.model is not None
        self.model = None
        self.processor = None
        self.loaded = False
        gc.collect()
        mps = getattr(self.torch, "mps", None)
        if mps is not None and hasattr(mps, "empty_cache"):
            try:
                mps.empty_cache()
            except Exception:
                pass
        cuda = getattr(self.torch, "cuda", None)
        if cuda is not None and cuda.is_available():
            try:
                cuda.empty_cache()
            except Exception:
                pass
        return was_loaded

    def unload(self) -> bool:
        """Release model and processor memory from GPU/MPS/CPU."""
        with self.lock:
            return self._unload_locked()

    def _idle_loop(self) -> None:
        interval = min(15.0, max(1.0, self._idle_unload_seconds / 4.0))
        while not self._stop_watchdog.wait(interval):
            if self.loaded and (time.monotonic() - self._last_used) >= self._idle_unload_seconds:
                self.unload_if_idle()

    def close(self) -> None:
        self._stop_watchdog.set()
        self.unload()

    def decide(self, audio: Path, questions: list[dict]) -> dict:
        answers = {}
        started = time.perf_counter()
        with self.lock:
            self._ensure_loaded()
            with _cached_audio_encoder(self.model, self.torch):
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
            self._last_used = time.monotonic()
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
            self._send(
                200,
                {
                    "model": MODEL,
                    "device": jev.device,
                    "ready": True,
                    "loaded": bool(getattr(jev, "loaded", True)),
                },
            )

        def _content_length(self) -> int | None:
            raw = self.headers.get("Content-Length")
            if raw is None or raw == "":
                return 0
            try:
                value = int(raw)
            except ValueError:
                return None
            return value if value >= 0 else None

        def do_POST(self):
            if self.path == "/unload":
                length = self._content_length()
                if length is None:
                    return self._send(400, {"error": "invalid Content-Length"})
                if length > MAX_BODY:
                    return self._send(413, {"error": "a request is at most 64 KiB"})
                if length > 0:
                    self.rfile.read(length)
                unloaded = bool(jev.unload()) if hasattr(jev, "unload") else False
                return self._send(200, {"unloaded": unloaded, "loaded": bool(getattr(jev, "loaded", False))})
            if self.path != "/decide":
                return self._send(404, {"error": "not found"})
            length = self._content_length()
            if length is None:
                return self._send(400, {"error": "invalid Content-Length"})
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
    parser.add_argument(
        "--idle-unload-seconds",
        type=float,
        default=DEFAULT_IDLE_UNLOAD_SECONDS,
        help="Unload weights after this many idle seconds (0 disables idle unload).",
    )
    parser.add_argument(
        "--lazy",
        action="store_true",
        help="Defer loading weights until the first /decide request.",
    )
    args = parser.parse_args(argv)
    roots = [r.resolve() for r in args.allow_root]
    if not args.checkpoint.is_absolute() or not args.checkpoint.is_dir():
        parser.error("--checkpoint must be an existing absolute directory")
    if any(not r.is_absolute() for r in args.allow_root):
        parser.error("--allow-root must be absolute")
    jev = Jev(
        args.checkpoint,
        idle_unload_seconds=args.idle_unload_seconds,
        load_immediately=not args.lazy,
    )
    server = serve(jev, roots, args.port)
    print(json.dumps({"status": "JEV_READY", "model": MODEL, "port": args.port}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        jev.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
