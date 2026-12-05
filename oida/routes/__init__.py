"""Modular FastAPI route builders for the oída local listening server."""

from __future__ import annotations

from types import SimpleNamespace


class ServerContext(SimpleNamespace):
    """Shared per-app runtime services and helpers passed to domain route builders."""
