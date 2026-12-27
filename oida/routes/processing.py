"""Explicit loopback processing handoff. All derivatives are owned by GERM."""

import hashlib
import json
from pathlib import Path
import os
import re
from typing import Literal
import httpx2 as httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from oida.akousma_bridge import germ_base_url, GermNotConfiguredError
from oida.routes.models import GatewayListenRequest
from oida.workspace_compat import workspace_generation, workspace_id
from oida.gateway import decision_first_refusal


class Handoff(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,72}$")
    operation: Literal["enhance", "harvest", "stems"]
    source: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    grant: Literal["derive-and-retain"]
    source_key: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    expected_revision: str | None = Field(default=None, min_length=1, max_length=256)
    model: str = "mock"
    seconds: float = Field(gt=0, le=60)
    start: float = Field(default=0, ge=0)
    prompt: str = Field(default="", max_length=256)
    anchors: list[tuple[Literal["+", "-"], float, float]] = Field(
        default_factory=list, max_length=24
    )
    count: Literal[2, 4, 6] = 2
    consent_granted: bool = Field(default=False, strict=True)
    listen_role: str | None = Field(default=None, pattern="^[a-z0-9_-]{1,40}$")
    route_preset: Literal["signal", "basic", "field", "music", "voice"] = "signal"


def processing_binding(identity, directory):
    try:
        workspace, generation = workspace_id(), workspace_generation()
    except ValueError as exc:
        raise HTTPException(409, "Conflicting workspace configuration") from exc
    if bool(workspace) != bool(generation) or generation == "pending":
        raise HTTPException(409, "Incomplete processing workspace")
    expected = hashlib.sha256(
        json.dumps(
            ["germ", workspace, generation, str(directory)], separators=(",", ":")
        ).encode()
    ).hexdigest()
    if not isinstance(identity, dict) or any(
        identity.get(key) != value
        for key, value in {
            "contract": "centaur/owner-identity/v1",
            "owner": "germ",
            "mode": "workspace" if workspace else "legacy",
            "workspace_id": workspace,
            "generation": generation,
            "binding": expected,
        }.items()
    ):
        raise HTTPException(
            409,
            "Processing owner does not match the configured workspace and output root",
        )
    if not workspace:
        return {}
    return {
        "X-Khipu-Workspace": workspace,
        "X-Khipu-Generation": generation,
        "X-Khipu-Binding": expected,
    }


def processing_artifact(directory: Path, request_id: str, role: str) -> Path:
    """Select existing owner entries by name without following artifact symlinks."""
    parent = directory / "processing"
    try:
        if not parent.is_symlink():
            for group in parent.iterdir():
                if group.name != request_id or group.is_symlink() or not group.is_dir():
                    continue
                for artifact in group.iterdir():
                    if (
                        artifact.name == f"{role}.wav"
                        and not artifact.is_symlink()
                        and artifact.is_file()
                        and artifact.resolve().is_relative_to(directory)
                    ):
                        return artifact
    except OSError:
        pass
    raise HTTPException(403, "Invalid processing artifact")


def process(req, guard, covenant_store, gateway):
    try:
        guard(
            "file",
            req.seconds,
            retain=True,
            consent=req.consent_granted,
            speech=req.operation == "enhance",
        )
    except HTTPException as exc:
        checker = covenant_store.engine()
        if exc.status_code != 423 or not checker:
            raise
        return decision_first_refusal(
            perception_path="oida_owned",
            source_type="file",
            refusal=str(exc.detail),
            covenant_engine=checker,
            remember=False,
        )
    try:
        base = germ_base_url()
    except GermNotConfiguredError as exc:
        raise HTTPException(
            503, "Configure an explicit local processing owner"
        ) from exc
    if not re.fullmatch(r"http://(?:localhost|127\.0\.0\.1):[1-9][0-9]{0,4}", base):
        raise HTTPException(403, "Processing requires a loopback owner")
    output_root = os.getenv("OIDA_GERM_OUTPUT_ROOT")
    if not output_root or not Path(output_root).is_absolute():
        raise HTTPException(422, "Select the local processing output root first")
    directory = Path(output_root).resolve()
    headers = {}
    if token := os.getenv("GERM_AUTH_TOKEN"):
        headers["Authorization"] = "Bearer " + token
    try:
        with httpx.Client(
            base_url=base,
            headers=headers,
            trust_env=False,
            timeout=760,
            follow_redirects=False,
        ) as client:
            identity = client.get("/owner/identity").raise_for_status().json()
            client.headers.update(processing_binding(identity, directory))
            result = client.post(
                "/process/" + req.operation,
                json=req.model_dump(
                    exclude_none=True,
                    exclude={
                        "listen_role",
                        "operation",
                        "route_preset",
                        "consent_granted",
                    },
                ),
            )
            if result.status_code != 200:
                raise HTTPException(
                    result.status_code if 400 <= result.status_code < 500 else 502,
                    "Processing unavailable or declined",
                )
            group = result.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, "Local processing owner unavailable") from exc
    if (
        not isinstance(group, dict)
        or group.get("id") != req.request_id
        or group.get("status") not in {"done", "failed", "cancelled", "needs_review"}
        or (
            group.get("status") == "done"
            and (
                group.get("source_sha256") != req.sha256
                or group.get("model") != req.model
                or group.get("operation") != req.operation
            )
        )
    ):
        raise HTTPException(409, "Different processing group")
    if not req.listen_role or group["status"] != "done":
        return {"group": group}
    output = next((o for o in group["outputs"] if o["role"] == req.listen_role), None)
    if not output:
        raise HTTPException(422, "Output role unavailable")
    target = processing_artifact(directory, req.request_id, req.listen_role)
    listening = gateway(
        GatewayListenRequest(
            path=str(target),
            route_preset=req.route_preset,
            consent_granted=req.consent_granted,
            expected_source_sha256=output["sha256"],
            remember=False,
        )
    )
    return {"group": group, "listening": listening}
