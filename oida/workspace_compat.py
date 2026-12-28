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


WORKSPACE_HEADER_NAMES = frozenset({
    "x-khipu-workspace",
    "x-khipu-generation",
    "x-khipu-binding",
    "x-telar-workspace",
    "x-telar-generation",
    "x-telar-binding",
    "x-centaur-workspace",
    "x-centaur-generation",
    "x-centaur-binding",
})


def _header_values(headers: Mapping[str, str], name: str) -> list[str]:
    if hasattr(headers, "getlist"):
        return list(headers.getlist(name))
    if hasattr(headers, "get_all"):
        return list(headers.get_all(name) or [])
    target = name.lower()
    return [value for key, value in headers.items() if key.lower() == target]


def has_workspace_binding_headers(headers: Mapping[str, str]) -> bool:
    return any(key.lower() in WORKSPACE_HEADER_NAMES for key in headers.keys())


def _compat_header(headers: Mapping[str, str], canonical: str, *legacy: str) -> str | None:
    current: str | None = None
    source: str | None = None
    for name in (canonical, *legacy):
        for value in _header_values(headers, name):
            if current is None:
                current, source = value, name
            elif current != value:
                raise ValueError(f"{source} conflicts with {name}")
    return current


def workspace_binding_headers(
    headers: Mapping[str, str],
) -> tuple[str | None, str | None, str | None]:
    return (
        _compat_header(headers, "x-khipu-workspace", "x-telar-workspace", "x-centaur-workspace"),
        _compat_header(headers, "x-khipu-generation", "x-telar-generation", "x-centaur-generation"),
        _compat_header(headers, "x-khipu-binding", "x-telar-binding", "x-centaur-binding"),
    )
