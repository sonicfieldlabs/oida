"""Narrow, blind projections of AKOÚŌ's save and direct benchmark requests."""

from __future__ import annotations

import base64
import io
import json
import re
import wave
from importlib.resources import files
from typing import Any

from akouo_contract import load_manifest
from akouo_contract.validation import contract_errors

from harness.types import empty_claim_taxonomy, empty_mediations, empty_risks
from oida.reasoning.providers.base import UrllibJsonTransport, endpoint_locality, validate_http_url

SAVE = "/api/runs"
DIRECT = "/api/runs/direct"
QUESTION = "What changes, when, and what cannot be established?"
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_AUDIO_BYTES = 25 * 1024 * 1024
_COMMANDS = {item["name"] for item in load_manifest()["commands"]}
_BLIND_ID = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")
_ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
# Only these complete, machine-formatted statements from harness.claim_mapper
# may survive projection. No search/replace on arbitrary prose or nested IDs.
_MEASUREMENT = re.compile(
    r"(?:Duration is [0-9]+\.[0-9]{2} seconds|Sample rate is [0-9]+ Hz|"
    r"Channel count is [0-9]+|(?:Peak amplitude|RMS level) is approx -?[0-9]+\.[0-9] dBFS|"
    r"Onset density is approx [0-9]+\.[0-9]{2} onsets per second)\."
)
_WITHHELD = "Blind projection. Only selected DSP measurements are included."


def _input(blind_object_name: str, focused: bool) -> dict:
    if not isinstance(blind_object_name, str) or not _BLIND_ID.fullmatch(blind_object_name):
        raise ValueError("blind_object_name must be opaque UUID4 hex")
    if type(focused) is not bool:
        raise ValueError("focused must be a boolean")
    return {
        "objectName": blind_object_name,
        "inputType": "mixed" if focused else "audio_file",
        "prompt": QUESTION if focused else "",
    }


def _model(model_id: str, provider: str, modality: str) -> dict:
    if any(not isinstance(v, str) or not _ALIAS.fullmatch(v) for v in (model_id, provider, modality)):
        raise ValueError("use public model, provider and modality aliases without paths")
    return {"id": model_id, "provider": provider, "modality": modality}


def _claims(taxonomy: dict) -> dict:
    clean = empty_claim_taxonomy()
    clean["measured"] = [
        {key: claim[key] for key in ("statement", "confidence", "source")}
        for claim in taxonomy["measured"]
        if claim.get("source") == "dsp" and _MEASUREMENT.fullmatch(claim["statement"])
    ]
    return clean


def _project(result: dict, blind_id: str) -> dict:
    if contract_errors("command-output", result):
        # Never forward validation errors containing private source values.
        raise ValueError("invalid AKOÚŌ command-output")
    if result["input_type"] != "audio_file" or not all(
        skill in result["skills_called"] for skill in result["execution_order"]
    ):
        raise ValueError("expected an audio command with declared skill IDs")
    outputs = []
    for output in result["outputs"]:
        if output["input_type"] not in {"audio_file", "model_output"}:
            raise ValueError("unsupported listening output type")
        claims = _claims(output["listening_claims"])
        outputs.append({
            "object_listened_to": blind_id,
            "input_type": output["input_type"],
            "listening_mode": output["listening_mode"],
            "listening_claims": claims,
            "what_appears": [item["statement"] for item in claims["measured"]],
            "what_remains_hidden": [_WITHHELD],
            "mediations": empty_mediations(),
            "risks": empty_risks(),
            "main_reading": _WITHHELD,
            "alternative_reading": "",
            "recommended_next_mode": output["recommended_next_mode"],
        })
    return {
        "command": result["command"],
        "object_listened_to": blind_id,
        "input_type": result["input_type"],
        "skills_called": list(result["skills_called"]),
        "execution_order": list(result["execution_order"]),
        "outputs": outputs,
        "synthesis": _WITHHELD,
        "claim_summary": _claims(result["claim_summary"]),
        "risks": [_WITHHELD],
        "recommended_next_mode": result["recommended_next_mode"],
    }


def build_save_benchmark_payload(
    *, blind_object_name: str, command_output: dict, model_id: str, provider: str,
    modality: str, focused: bool = False,
) -> dict:
    """Save a completed audio command. No raw audio or model prose."""
    request_input = _input(blind_object_name, focused)
    result = _project(command_output, blind_object_name)
    if contract_errors("command-output", result):
        raise ValueError("invalid projected AKOÚŌ command-output")
    return {
        "result": result,
        "input": request_input,
        "model": _model(model_id, provider, modality),
        "agent": {"id": "oida", "type": "local-oida"},
    }


def _check_wav(data: bytes) -> None:
    """Require canonical PCM16. Even a valid RIFF may carry a filename or tags."""
    if type(data) is not bytes or not 44 < len(data) <= MAX_AUDIO_BYTES:
        raise ValueError("expected a bounded WAV attachment")
    try:
        with wave.open(io.BytesIO(data), "rb") as src:
            channels, width, rate, frames, *_ = src.getparams()
            if width != 2 or channels not in (1, 2) or not 8000 <= rate <= 192000:
                raise ValueError("unsupported PCM format")
            pcm = src.readframes(frames)
        canonical = io.BytesIO()
        with wave.open(canonical, "wb") as dst:
            dst.setparams((channels, width, rate, frames, "NONE", "not compressed"))
            dst.writeframes(pcm)
        if not frames or len(pcm) != frames * width * channels or canonical.getvalue() != data:
            raise ValueError("noncanonical WAV")
    except (wave.Error, EOFError, ValueError, OverflowError, RuntimeError):
        raise ValueError("expected metadata-free canonical PCM16 WAV") from None


def build_direct_benchmark_payload(
    *, blind_object_name: str, command: str, audio_wav: bytes, model_id: str,
    provider: str, focused: bool = False, max_tokens: int = 512,
) -> dict:
    """Request a new audio run. This is a requested transport, never a receipt."""
    request_input = _input(blind_object_name, focused)
    if not isinstance(command, str) or command not in _COMMANDS:
        raise ValueError("unknown AKOÚŌ command")
    if type(max_tokens) is not int or max_tokens <= 0:
        raise ValueError("max_tokens must be a positive integer")
    _check_wav(audio_wav)
    return {
        "command": command,
        "input": {
            **request_input,
            "blindObjectName": blind_object_name,
            "audioPayload": {
                "fileName": f"{blind_object_name}.wav",
                "fileType": "audio/wav",
                "format": "wav",
                "dataBase64": base64.b64encode(audio_wav).decode("ascii"),
            },
        },
        "model": _model(model_id, provider, "audio"),
        "options": {"audioMode": "chat-input-audio", "maxTokens": max_tokens},
    }


def validate_payload(endpoint: str, payload: dict) -> dict:
    """Rebuild the allowed projection and reject any changes, including extras."""
    try:
        source, model = payload["input"], payload["model"]
        common = dict(
            blind_object_name=source["objectName"], focused=source["prompt"] == QUESTION,
            provider=model["provider"], model_id=model["id"],
        )
        if endpoint == SAVE:
            clean = build_save_benchmark_payload(
                **common, command_output=payload["result"], modality=model["modality"]
            )
        elif endpoint == DIRECT:
            encoded = source["audioPayload"]["dataBase64"]
            if len(encoded) > 4 * ((MAX_AUDIO_BYTES + 2) // 3):
                raise ValueError("oversized attachment")
            clean = build_direct_benchmark_payload(
                **common, command=payload["command"], max_tokens=payload["options"]["maxTokens"],
                audio_wav=base64.b64decode(encoded, validate=True),
            )
        else:
            raise ValueError("unknown endpoint")
        if clean != payload:
            raise ValueError("noncanonical payload")
        return clean
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("invalid blind benchmark payload for endpoint") from None


def validate_fixtures() -> None:
    for endpoint, name in ((SAVE, "save"), (DIRECT, "direct")):
        fixture = files("bench_adapter").joinpath("fixtures", f"{name}.json")
        validate_payload(endpoint, json.loads(fixture.read_text(encoding="utf-8")))


def post_payload(
    url: str, payload: dict[str, Any], timeout: int = 120, *, allow_export: bool = False,
) -> dict:
    """Explicit loopback opt-in only. The pilot never calls this function."""
    parsed = validate_http_url(url)
    if endpoint_locality(url) != "local":
        raise ValueError("benchmark export requires a loopback endpoint")
    if allow_export is not True:
        raise ValueError("benchmark export requires explicit authorization")
    validate_fixtures()
    clean = validate_payload(parsed.path, payload)
    response = UrllibJsonTransport(max_response_bytes=MAX_RESPONSE_BYTES).request(
        "POST", url, payload=clean, timeout=timeout,
    )
    if not isinstance(response.data, dict):
        raise ValueError("benchmark server returned a non-object JSON response")
    return response.data
