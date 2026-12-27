import base64
import io
import json
import wave
from copy import deepcopy
from importlib.resources import files
from unittest.mock import patch
from uuid import uuid4

import pytest
from akouo_contract.validation import contract_errors

from bench_adapter import client
from harness.akouo.command import build_command_output

ID = "ed59c7ac880b4196ac0c40e54039026f"
COMMON = {"blind_object_name": ID, "provider": "local"}


def sample() -> bytes:
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, 16000, 1, "NONE", "not compressed"))
        wav.writeframes(bytes(2))
    return data.getvalue()


def direct(**overrides):
    return client.build_direct_benchmark_payload(**{
        **COMMON, "model_id": "fixture-runner", "command": "/tech",
        "audio_wav": sample(), "focused": True, **overrides,
    })


def command():
    return build_command_output(
        {
            "source": {"path": "/private/secret-session.wav"},
            "dsp": {"features": {"rmsDbfs": -36.5}},
        },
        command="/tech", mode="signal-inspection-listening",
    )


def save(**overrides):
    return client.build_save_benchmark_payload(**{
        **COMMON, "model_id": "oida-dsp", "modality": "signal-measurement",
        "command_output": command(), **overrides,
    })


def test_nested_owner_fixtures_match_real_harness_and_are_disjoint():
    client.validate_fixtures()
    for name, builder, endpoint in [("direct", direct, client.DIRECT), ("save", save, client.SAVE)]:
        golden = files("bench_adapter").joinpath("fixtures", f"{name}.json")
        payload = builder()
        assert payload == json.loads(golden.read_text("utf-8"))
        assert client.validate_payload(endpoint, payload) == payload
        with pytest.raises(ValueError):
            client.validate_payload(client.DIRECT if name == "save" else client.SAVE, payload)
    assert not contract_errors("command-output", save()["result"])
    assert "audioMode" not in json.dumps(save())
    audio = direct()["input"]["audioPayload"]
    assert audio["fileName"] == ID + ".wav"
    assert base64.b64decode(audio["dataBase64"]) == sample()
    assert direct(focused=False)["input"]["inputType"] == "audio_file"


def test_blind_projection_is_allowlisted_even_for_schema_valid_nested_prose():
    result = command()
    private = "secret-session"
    result["synthesis"] = private
    result["risks"] = [private]
    output = result["outputs"][0]
    output["apparatus"]["capture_notes"] = [private]
    output["main_reading"] = private
    output["what_appears"] = [private]
    output["listening_claims"]["measured"][0]["basis"] = private
    output["listening_claims"]["measured"].append({
        "statement": "RMS level is approx -10.0 dBFS. " + private,
        "source": "dsp", "confidence": "medium",
    })
    result["claim_summary"]["inferred"].append({"statement": private, "confidence": "low"})
    original = deepcopy(result)
    payload = save(command_output=result)
    assert payload == save()
    assert result == original
    assert private not in json.dumps(payload)


@pytest.mark.parametrize("invalid", [None, "", "sweep.wav", "../song", "mix-a", "0" * 32,
                                      ID + "\n", "file://" + ID, ID.upper(), str(uuid4())])
def test_opaque_id_required(invalid):
    for builder in (save, direct):
        with pytest.raises(ValueError, match="opaque"):
            builder(blind_object_name=invalid)


def test_no_legacy_flat_payload_or_implicit_filename():
    with pytest.raises(TypeError):
        client.build_direct_benchmark_payload(
            audio_path="/private/song.wav", command_output={}, model_id="dsp"
        )
    with pytest.raises(ValueError):
        save(command_output={"command": "/tech"})
    with pytest.raises(ValueError):
        direct(command="/unrecognized")
    with pytest.raises(ValueError):
        direct(max_tokens=True)
    for field in ("provider", "model_id", "modality"):
        with pytest.raises(ValueError):
            save(**{field: "private/session.wav"})


def test_reject_malformed_truncated_or_tagged_wave():
    wav = sample()
    extra = b"JUNK\x0c\0\0\0personal.wav"
    decorated = wav[:4] + (len(wav) + len(extra) - 8).to_bytes(4, "little") + wav[8:36] + extra + wav[36:]
    for bad in (b"", b"X" * len(wav), wav[:-1], wav + b"private", decorated):
        with pytest.raises(ValueError):
            direct(audio_wav=bad)


def test_export_validates_route_authorization_fixtures_and_content_before_transport():
    local = "http://127.0.0.1:8787"
    with patch.object(client, "UrllibJsonTransport") as transport:
        with pytest.raises(ValueError, match="loopback"):
            client.post_payload("https://example.invalid/api/runs", save(), allow_export=True)
        with pytest.raises(ValueError, match="explicit"):
            client.post_payload(local + client.DIRECT, direct())
        for suffix in ("/elsewhere", client.SAVE, client.DIRECT + "?key=secret"):
            with pytest.raises(ValueError):
                client.post_payload(local + suffix, direct(), allow_export=True)
        for key in ("originalPrompt", "tags", "audioInspection", "audioAsset", "blindObjectName"):
            tampered = direct()
            tampered["input"][key] = "original.wav"
            with pytest.raises(ValueError):
                client.post_payload(local + client.DIRECT, tampered, allow_export=True)
        tampered = save()
        tampered["result"]["outputs"][0]["main_reading"] = "secret"
        with pytest.raises(ValueError):
            client.post_payload(local + client.SAVE, tampered, allow_export=True)
        with patch.object(client, "validate_fixtures", side_effect=ValueError("drift")):
            with pytest.raises(ValueError, match="drift"):
                client.post_payload(local + client.SAVE, save(), allow_export=True)
        transport.assert_not_called()
        transport.return_value.request.return_value.data = {"id": "test"}
        assert client.post_payload(local + client.SAVE, save(), allow_export=True) == {"id": "test"}
        transport.return_value.request.assert_called_once_with(
            "POST", local + client.SAVE, payload=save(), timeout=120,
        )
