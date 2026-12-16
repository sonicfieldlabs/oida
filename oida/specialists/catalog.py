"""Bounded display snapshots for deeply verified specialist bundles.

Only the listening options route uses this view. Execution and the registry
retain the original verifier, including the complete package inventory.
"""

import os
from copy import copy
from pathlib import Path
from threading import Lock, Thread
from time import monotonic

from . import deep
from .runtime import Specialists


def fingerprint(entry):
    """Cheap invalidation for pinned files and roots. Nested additions need the full walk."""
    if os.getenv("OIDA_RESEARCH_PROFILE") != "noncommercial_research":
        return None
    try:

        def stamp(path):
            info = os.stat(path)
            return (
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )

        env = Path(entry["python"]).parent.parent
        paths = [
            *entry["files"],
            entry["python"],
            env / "pyvenv.cfg",
            env / "lib",
            env / "lib/python3.13/site-packages",
            Path(entry["checkpoint"]).parent,
        ]
        return tuple(stamp(path) for path in paths)
    except (OSError, KeyError, TypeError, ValueError):
        return None


class SpecialistCatalog:
    refresh_after = 20
    expires_after = 60

    def __init__(self, owner):
        self.owner = owner
        self.lock = Lock()
        self.refreshing = False
        self.entries = {
            key: entry
            for key, entry in getattr(owner, "entries", {}).items()
            if entry.get("provisioning") == deep.CONTRACT
        }
        # Construction follows synchronous registry admission. No cache survives a restart.
        self.checked = {
            key: (monotonic(), fingerprint(entry))
            for key, entry in self.entries.items()
        }

    def _refresh(self):
        try:
            for key, entry in self.entries.items():
                valid = None
                try:
                    before = fingerprint(entry)
                    if (
                        before
                        and not self.owner.verify(entry)
                        and fingerprint(entry) == before
                    ):
                        valid = before
                except Exception:
                    # A failed optional deployment cannot hide its neighbours.
                    pass
                with self.lock:
                    self.checked[key] = (monotonic(), valid)
        finally:
            with self.lock:
                self.refreshing = False

    def options(self, snapshot):
        if not self.entries:
            return self.owner.options(snapshot)
        with self.lock:
            checked = self.checked.copy()
        status = {}
        due = False
        for key, entry in self.entries.items():
            when, previous = checked[key]
            current = fingerprint(entry)
            age = max(0, monotonic() - when)
            changed = current != previous
            due |= age >= self.refresh_after or (changed and previous is not None)
            status[key] = dict(
                age_seconds=round(age, 2),
                stale=not current or changed or age >= self.expires_after,
            )
        with self.lock:
            if due and not self.refreshing:
                self.refreshing = True
                Thread(
                    target=self._refresh, name="specialist-catalog", daemon=True
                ).start()
            refreshing = self.refreshing

        def display_check(entry):
            key = (entry["task"], entry["manifest"]["id"])
            if key not in status or entry is not self.entries[key]:
                return self.owner.verify(entry)
            return ["Admission changed or expired"] if status[key]["stale"] else []

        view = copy(self.owner)
        view.verify = display_check
        rows = Specialists.options(view, snapshot)
        for task in rows:
            for row in task["deployments"]:
                info = status.get((task["id"], row["id"]))
                if info:
                    row["catalog_check"] = {**info, "refreshing": refreshing}
        return rows
