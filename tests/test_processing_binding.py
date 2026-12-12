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
