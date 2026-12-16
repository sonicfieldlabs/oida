import hashlib
import json

import pytest
from fastapi import HTTPException

from oida.routes.processing import processing_binding


def test_processing_must_match_both_workspace_and_output_root(tmp_path, monkeypatch):
    monkeypatch.setenv("KHIPU_WORKSPACE_ID", "expected")
    monkeypatch.setenv("KHIPU_WORKSPACE_GENERATION", "seven")
    for key in (
        "TELAR_WORKSPACE_ID",
        "TELAR_WORKSPACE_GENERATION",
        "LISTENINGSTACK_WORKSPACE_ID",
        "LISTENINGSTACK_WORKSPACE_GENERATION",
    ):
        monkeypatch.delenv(key, raising=False)
    binding = hashlib.sha256(
        json.dumps(
            ["germ", "expected", "seven", str(tmp_path)], separators=(",", ":")
        ).encode()
    ).hexdigest()
    identity = dict(
        contract="centaur/owner-identity/v1",
        owner="germ",
        workspace_id="expected",
        generation="seven",
        binding=binding,
        mode="workspace",
    )
    assert processing_binding(identity, tmp_path)["X-Khipu-Binding"] == binding
    for key in identity:
        with pytest.raises(HTTPException, match="does not match"):
            processing_binding({**identity, key: "other"}, tmp_path)
    with pytest.raises(HTTPException):
        processing_binding(identity, tmp_path / "different")


def test_processing_artifact_requires_a_real_owner_file(tmp_path):
    from oida.routes.processing import processing_artifact

    root = tmp_path / "processing"
    group = root / "job"
    group.mkdir(parents=True)
    artifact = group / "voice.wav"
    artifact.touch()
    assert processing_artifact(tmp_path, "job", "voice") == artifact
    (group / "alias.wav").symlink_to(artifact)
    (root / "other").symlink_to(group)
    for job, role in (
        ("job", "alias"),
        ("other", "voice"),
        ("../job", "voice"),
        ("job", "../job/voice"),
        ("job", "missing"),
    ):
        with pytest.raises(HTTPException) as exc:
            processing_artifact(tmp_path, job, role)
        assert exc.value.status_code == 403
    root.rename(tmp_path / "moved")
    root.symlink_to(tmp_path / "moved")
    with pytest.raises(HTTPException):
        processing_artifact(tmp_path, "job", "voice")
