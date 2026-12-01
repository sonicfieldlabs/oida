"""Audio decisions before a listening: an audio decision model chooses the AKOÚŌ route.

With ``route_preset: "auto"`` a listening first asks an audio decision model on this computer
(Qwen-Audio-3.1-Jev-Tiny, served by ``scripts/jev_worker.py`` at ``OIDA_AUDIO_DECISIONS_URL``) two
questions about the excerpt: whether a person speaks in it, and what it mostly is. The answers are
probabilities from a named model, kept on the listening event as ``audio_route``
(``oida/audio-route/v1``) and typed as inferred, never as heard or measured. From them the
listening takes one route:

- speech, when the owner allows speech routes for this listening: ``voice``; otherwise ``basic``;
- music: ``music``; an environmental or natural scene: ``field``;
- noise, static or a steady tone, said with confidence: ``signal`` (measured DSP facts, no model
  pass);
- anything said with less confidence: ``basic``.

When the model is not configured, not reachable or cannot decide, the listening takes ``basic``
and the record says why. Recursive deciders read the same block: AKOÚŌ's decider re-listens with
the ear the audio asked for, and a local planner sees it beside the records.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

CONTRACT = "oida/audio-route/v1"
#: The route a listening takes when the audio cannot be decided.
FALLBACK = "basic"
#: Below this the decision model's answer does not choose a route.
CONFIDENT = 0.6
#: A speech probability at or above this counts as speech.
SPEECH = 0.8

KINDS = {
    "music": "Music: instruments, singing, rhythm or melody",
    "environment": (
        "Environmental or natural sound: water, wind, rain, animals, birds, insects, a room's "
        "ambience, traffic or machines in a place"
    ),
    "speech": "Human speech",
    "noise": "Broadband electronic noise or radio static with no recognisable source",
    "tone": "A steady electronic tone or test signal",
}
QUESTIONS = [
    {
        "id": "speech",
        "task": "noul",
        "question": "Is there human speech in audio_0?",
        "criteria": {"true": "Speech is present", "false": "No speech"},
    },
    {"id": "kind", "task": "choice", "question": "What is the main content of audio_0?", "criteria": KINDS},
]
#: The route each kind of audio takes, and the AKOÚŌ ear it asks for.
ROUTES = {
    "music": ("music", "musical-aesthetic-listening"),
    "environment": ("field", "ecological-posthuman-listening"),
    "noise": ("signal", "signal-inspection-listening"),
    "tone": ("signal", "signal-inspection-listening"),
    "speech": ("voice", "voice-speech-listening"),
}


def configured_url() -> str | None:
    value = os.environ.get("OIDA_AUDIO_DECISIONS_URL", "").strip().rstrip("/")
    return value if value.startswith(("http://127.0.0.1:", "http://localhost:")) else None


_HEALTH: dict = {}
#: How long an answer about the model's health stands; the listening options are read often.
HEALTH_SECONDS = 30.0


def health(url: str | None = None, *, timeout: float = 1.0) -> dict:
    """Whether the decision model answers, for the listening options (read at most every 30 s)."""
    url = url or configured_url()
    if not url:
        return {"configured": False, "available": False}
    cached = _HEALTH.get(url)
    if cached and time.monotonic() - cached[0] < HEALTH_SECONDS:
        return dict(cached[1])
    try:
        value = _request(url + "/health", None, timeout)
        found = {"configured": True, "available": bool(value.get("ready")), "model": value.get("model"), "device": value.get("device")}
    except (OSError, ValueError):
        found = {"configured": True, "available": False}
    _HEALTH[url] = (time.monotonic(), found)
    return dict(found)


def _request(url: str, body: dict | None, timeout: float) -> dict:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        value = json.loads(response.read(256 * 1024))
    if not isinstance(value, dict):
        raise ValueError("the decision model answered with something other than an object")
    return value


def choose(answers: dict, *, allow_speech: bool) -> dict:
    """The route a listening takes from the model's answers, with the reason, as a pure function."""
    speech = float(((answers.get("speech") or {}).get("noul")) or 0.0)
    kind_answer = answers.get("kind") or {}
    probabilities = {k: float(v) for k, v in (kind_answer.get("probabilities") or {}).items() if k in KINDS}
    kind = max(probabilities, key=probabilities.get) if probabilities else None
    confidence = probabilities.get(kind, 0.0) if kind else 0.0
    if speech >= SPEECH:
        if allow_speech:
            preset, ear, why = "voice", "voice-speech-listening", f"Speech is present ({speech:.2f})."
        else:
            preset, ear = FALLBACK, "voice-speech-listening"
            why = f"Speech is present ({speech:.2f}); speech routes are not allowed for this listening, so it is heard generally."
        return dict(kind="speech", confidence=round(speech, 4), preset=preset, primary_ear=ear, reason=why)
    if kind and kind != "speech" and confidence >= CONFIDENT:
        preset, ear = ROUTES[kind]
        return dict(kind=kind, confidence=round(confidence, 4), preset=preset, primary_ear=ear,
                    reason=f"Mostly {kind} ({confidence:.2f}).")  # fmt: skip
    return dict(kind=kind, confidence=round(confidence, 4), preset=FALLBACK, primary_ear=None,
                reason="The audio decision is not confident enough to choose a specific route.")  # fmt: skip


def decide_route(path, *, allow_speech: bool = False, url: str | None = None, timeout: float = 30.0) -> dict:
    """Ask the decision model about an excerpt and choose its route. Never raises: a model that
    is not there or cannot decide leaves the listening on the general route, said in the block."""
    url = url or configured_url()
    started = time.perf_counter()
    block = {"contract": CONTRACT, "requested": "auto", "evidence_status": "inferred", "allow_speech": allow_speech}
    if not url:
        return {**block, "preset": FALLBACK, "status": "unconfigured",
                "reason": "No audio decision model is configured; the listening is heard generally."}  # fmt: skip
    try:
        value = _request(url + "/decide", {"audio": str(path), "questions": QUESTIONS}, timeout)
        answers = value.get("answers")
        if not isinstance(answers, dict):
            raise ValueError("no answers")
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return {**block, "preset": FALLBACK, "status": "unavailable",
                "reason": f"The audio decision model did not decide ({type(exc).__name__}); the listening is heard generally.",
                "ms": round(1000 * (time.perf_counter() - started))}  # fmt: skip
    chosen = choose(answers, allow_speech=allow_speech)
    return {**block, **chosen, "status": "decided", "model": value.get("model"), "device": value.get("device"),
            "answers": answers, "ms": round(1000 * (time.perf_counter() - started))}  # fmt: skip


def context_view(block) -> dict | None:
    """What a recursive decider reads of a record's audio route: no paths, no audio."""
    if not isinstance(block, dict) or block.get("contract") != CONTRACT or block.get("status") != "decided":
        return None
    return {key: block.get(key) for key in ("kind", "confidence", "preset", "primary_ear", "model", "evidence_status")}
