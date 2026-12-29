from __future__ import annotations

import os
import re
import threading

from oida.reasoning.providers.base import UrllibJsonTransport, join_url
from oida.workspace_compat import _compat_env, workspace_generation, workspace_id


MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_owner_lock = threading.Lock()
_owners: dict[str, tuple[str | None, str | None, str]] = {}


def _headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = dict(extra or {})
    token = os.getenv("OIDA_AUTH_TOKEN") or os.getenv("HMM_AUTH_TOKEN") or os.getenv("AEAR_AUTH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _owner_headers(server: str, *, timeout: int) -> dict[str, str]:
    """Recheck this process's intended owner before sending any private payload."""
    expected = workspace_id()
    generation = workspace_generation()
    binding = _compat_env(
        "KHIPU_WORKSPACE_BINDING", "TELAR_WORKSPACE_BINDING", "LISTENINGSTACK_WORKSPACE_BINDING"
    )
    url = join_url(server, "/owner/identity")
    owner = UrllibJsonTransport(max_response_bytes=8192).request(
        "GET", url, headers=_headers(), timeout=min(timeout, 5)
    ).data
    if (
        not isinstance(owner, dict)
        or owner.get("contract") != "centaur/owner-identity/v1"
        or owner.get("owner") != "oida"
        or not isinstance(owner.get("binding"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", owner["binding"])
    ):
        raise ValueError("Invalid Oída owner identity")
    identity = (owner.get("workspace_id"), owner.get("generation"), owner["binding"])
    if owner.get("mode") == "workspace":
        if not expected:
            raise ValueError("Set KHIPU_WORKSPACE_ID to the intended Oída workspace before connecting")
        if not all(isinstance(value, str) and re.fullmatch(r"[!-~]+", value) for value in identity[:2]):
            raise ValueError("Invalid Oída workspace identity")
    elif owner.get("mode") != "legacy" or identity[:2] != (None, None):
        raise ValueError("Invalid standalone Oída owner identity")
    if any(want is not None and want != got for want, got in zip((expected, generation, binding), identity)):
        raise ValueError("Oída owner does not match the configured workspace")
    with _owner_lock:
        if _owners.setdefault(url, identity) != identity:
            raise ValueError("Oída owner changed. Verify the workspace and restart this client")
    if owner["mode"] == "legacy":
        return {}
    return {
        "X-Khipu-Workspace": owner["workspace_id"],
        "X-Khipu-Generation": owner["generation"],
        "X-Khipu-Binding": owner["binding"],
    }


def get_json(server: str, endpoint: str, timeout: int = 120) -> dict[str, object]:
    return _request_json("GET", server, endpoint, timeout=timeout)


def post_json(server: str, endpoint: str, payload: dict[str, object], timeout: int = 600) -> dict[str, object]:
    return _request_json("POST", server, endpoint, payload=payload, timeout=timeout)


def put_json(server: str, endpoint: str, payload: dict[str, object], timeout: int = 600) -> dict[str, object]:
    return _request_json("PUT", server, endpoint, payload=payload, timeout=timeout)


def _request_json(
    method: str,
    server: str,
    endpoint: str,
    *,
    payload: dict[str, object] | None = None,
    timeout: int,
) -> dict[str, object]:
    # Lifecycle health checks must distinguish a running daemon from an absent
    # one even when its workspace is not the one selected for this client.
    headers = {}
    if method != "GET" or endpoint not in {"/health", "/owner/identity"}:
        paired = _owner_headers(server, timeout=timeout)
        route = endpoint.split("?", 1)[0]
        if method != "GET" or route.startswith(("/owner/changes", "/akousmata/auditum", "/library/api/auditum")):
            headers = paired
    response = UrllibJsonTransport(max_response_bytes=MAX_RESPONSE_BYTES).request(
        method,
        join_url(server, endpoint),
        payload=payload,
        headers=_headers(headers),
        timeout=timeout,
    )
    if not isinstance(response.data, dict):
        raise ValueError("Oída server returned a non-object JSON response")
    return response.data
