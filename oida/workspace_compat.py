"""Canonical KHIPU_* / X-Khipu-* workspace binding readers with legacy fallback.

``KHIPU_WORKSPACE_*`` and ``X-Khipu-*`` are canonical. Former ``TELAR_*`` /
``LISTENINGSTACK_*`` and ``X-Telar-*`` / ``X-Centaur-*`` spellings remain readable
as fallbacks, and conflicting canonical/legacy values fail closed.
"""

from __future__ import annotations

import os
from collections.abc import Mapping


def _compat_env(canonical: str, *legacy: str) -> str | None:
    current = os.getenv(canonical)
    source = canonical
    for name in legacy:
        former = os.getenv(name)
        if former is None:
            continue
        if current is None:
            current, source = former, name
        elif current != former:
            raise ValueError(f"{source} conflicts with legacy {name}")
    return current


def workspace_id() -> str | None:
    return _compat_env(
        "KHIPU_WORKSPACE_ID",
        "TELAR_WORKSPACE_ID",
        "LISTENINGSTACK_WORKSPACE_ID",
    )


def workspace_generation() -> str | None:
    return _compat_env(
        "KHIPU_WORKSPACE_GENERATION",
        "TELAR_WORKSPACE_GENERATION",
        "LISTENINGSTACK_WORKSPACE_GENERATION",
    )


def _compat_header(headers: Mapping[str, str], canonical: str, *legacy: str) -> str | None:
    current = headers.get(canonical)
    source = canonical
    for name in legacy:
        former = headers.get(name)
        if former is None:
            continue
        if current is None:
            current, source = former, name
        elif current != former:
            raise ValueError(f"{source} conflicts with legacy {name}")
    return current


def workspace_binding_headers(
    headers: Mapping[str, str],
) -> tuple[str | None, str | None, str | None]:
    return (
        _compat_header(headers, "x-khipu-workspace", "x-telar-workspace", "x-centaur-workspace"),
        _compat_header(headers, "x-khipu-generation", "x-telar-generation", "x-centaur-generation"),
        _compat_header(headers, "x-khipu-binding", "x-telar-binding", "x-centaur-binding"),
    )
