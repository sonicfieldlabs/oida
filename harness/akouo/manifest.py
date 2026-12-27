"""Check a configured AKOÚŌ checkout against Oída's installed owner contract."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from harness.akouo.loader import default_akouo_root
from harness.types import AKOUO_OWNER


def manifest_path(root: str | Path | None = None) -> Path:
    base = Path(root).expanduser() if root else default_akouo_root()
    return base / "akouo.manifest.json"


def load_manifest(root: str | Path | None = None) -> dict[str, Any] | None:
    """The upstream contract, or None when the akouo checkout predates v0.6."""
    path = manifest_path(root)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_presets(root: str | Path | None = None) -> list[dict[str, Any]]:
    """Upstream portable presets ([] when unavailable)."""
    manifest = load_manifest(root)
    if not manifest:
        return []
    base = Path(root).expanduser() if root else default_akouo_root()
    presets_file = base / str(manifest.get("presets_file") or "presets/presets.json")
    if not presets_file.exists():
        return []
    data = json.loads(presets_file.read_text(encoding="utf-8"))
    presets = data.get("presets")
    return presets if isinstance(presets, list) else []


def drift_errors(root: str | Path | None = None) -> list[str] | None:
    """Flag changes to guidance, full command chains, and claim permissions.

    The installed wheel supplies runtime instructions. A separate checkout is
    only a comparison target, even if its command names still match.
    """
    manifest = load_manifest(root)
    if manifest is None:
        return None
    keys = (
        "contract",
        "akouo_version",
        "skills",
        "commands",
        "evidence_ladder",
        "command_permission_overrides",
        "schemas",
    )
    return [
        f"AKOÚŌ {key} differs from installed owner {AKOUO_OWNER['contract']}"
        for key in keys
        if manifest.get(key) != AKOUO_OWNER.get(key)
    ]
