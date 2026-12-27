"""One durable operation key across adapters, processes and restarts."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .contracts import REVISION, Refusal, decode, require
from .isolation import private


def _accounting(receipt):
    """Private digests and context provenance belong only to the transient response."""
    keep = {
        "contract",
        "operation",
        "requested",
        "transport",
        "version",
        "billing",
        "audio_ms",
        "reserved_tokens",
        "usage",
        "thread_id",
        "turn_id",
        "session_id",
        "prompt_id",
        "submitted",
        "delivery",
        "completion",
        "status",
        "error",
        "probe",
        "probe_verified",
        "installation",
        "cancellation",
        "effective_model",
        "rerouted",
        "qualification",
    }
    return json.dumps({key: value for key, value in receipt.items() if key in keep})


class Ledger:
    def __init__(self, root: Path):
        self.path = root / "usage.sqlite3"

    @contextmanager
    def transaction(self):
        private(self.path.parent, directory=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        private(self.path)
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS operations(
                operation TEXT PRIMARY KEY, harness TEXT NOT NULL, state TEXT NOT NULL,
                audio_ms INTEGER NOT NULL, tokens INTEGER NOT NULL, receipt TEXT)""")
            yield db

    def receipt(self, operation):
        if not self.path.exists():
            return None
        private(self.path.parent, directory=True)
        private(self.path)
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            row = db.execute(
                "SELECT state, receipt FROM operations WHERE operation=?", (operation,)
            ).fetchone()
        if not row:
            return None
        return dict(decode(row[1]) if row[1] else {}, reservation=row[0])

    @contextmanager
    def lease(self, harness):
        # An out-of-process owner can reconcile a crashed sender, never a live turn.
        import fcntl

        private(self.path.parent, directory=True)
        lock = self.path.with_name(harness + ".lock")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            private(lock)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refusal("reservation_pending") from None
            yield
        finally:
            os.close(fd)

    def reconcile(self, operation, tokens, *, confirmed_terminal=False):
        """Operator evidence closes accounting only. It cannot create a successful result."""
        require(
            confirmed_terminal is True and type(tokens) is int and 0 <= tokens <= 10**12,
            "terminal_evidence_required",
        )
        prior = self.receipt(operation)
        require(prior and prior["reservation"] in ("held", "pending"), "not_held")
        harness = prior["requested"]["harness"]
        require(harness in ("codex", "antigravity"), "invalid_record")
        with self.lease(harness), self.transaction() as db:
            prior.update(reservation="settled", operator_reported_tokens=tokens)
            changed = db.execute(
                "UPDATE operations SET state='settled',tokens=?,receipt=? "
                "WHERE operation=? AND state IN ('held','pending')",
                (tokens, json.dumps(prior), operation),
            )
            require(changed.rowcount == 1, "not_held")
        return prior

    def approved(self, settings, harness):
        for operation in settings.approved_probes:
            proof = self.receipt(operation)
            if (
                proof
                and proof.get("contract") == REVISION
                and proof.get("reservation") == "settled"
                and proof.get("status") == "completed"
                and proof.get("probe_verified") is True
                and proof.get("probe") is True
                and proof.get("operation") == operation
                and proof["requested"]["harness"] == harness
                and proof.get("installation")
                == settings.deployment(harness, settings.revision(harness))
            ):
                yield proof["requested"], operation

    @staticmethod
    def budget(db, request, settings, packet):
        # Pending includes a crash between durable handoff and settlement.
        calls, ms, tokens, blocked = db.execute(
            """
            SELECT count(*), coalesce(sum(audio_ms),0), coalesce(sum(tokens),0),
            count(*) FILTER (WHERE state IN ('pending','held'))
            FROM operations WHERE harness=? AND state IN ('pending','held','settled')
        """,
            (request.harness,),
        ).fetchone()
        require(not blocked, "reservation_pending")
        require(
            calls < settings.calls
            and ms + packet.audio_ms <= settings.audio_ms
            and tokens + settings.tokens_per_turn <= settings.tokens,
            "budget_exceeded",
        )

    def claim(self, request, settings, packet):
        # Burn the operation ID before any network activity. Pre-send failures
        # cannot spend budget. Two concurrent processes cannot claim the same ID.
        with self.transaction() as db:
            require(
                not db.execute(
                    "SELECT 1 FROM operations WHERE operation=?", (request.operation,)
                ).fetchone(),
                "operation_replayed",
            )
            self.budget(db, request, settings, packet)
            db.execute(
                "INSERT INTO operations VALUES(?,?,'unused',?,?,NULL)",
                (request.operation, request.harness, packet.audio_ms, settings.tokens_per_turn),
            )

    def reserve(self, request, settings, packet, receipt):
        with self.transaction() as db:
            self.budget(db, request, settings, packet)
            result = db.execute(
                "UPDATE operations SET state='pending',receipt=? "
                "WHERE operation=? AND state='unused'",
                (_accounting(receipt), request.operation),
            )
            require(result.rowcount == 1, "operation_replayed")

    def finish(self, receipt):
        state = "unused"
        tokens = receipt["reserved_tokens"]
        if receipt["submitted"]:
            state = "held"
            if (
                receipt.get("completion")
                and receipt.get("usage")
                and receipt["usage"]["totalTokens"] > 0
            ):
                state = "settled"
                tokens = receipt["usage"]["totalTokens"]
        receipt["reservation"] = state
        with self.transaction() as db:
            result = db.execute(
                "UPDATE operations SET state=?,tokens=?,receipt=? WHERE operation=? AND state=?",
                (
                    state,
                    tokens,
                    _accounting(receipt),
                    receipt["operation"],
                    "pending" if receipt["submitted"] else "unused",
                ),
            )
            require(result.rowcount == 1, "missing_reservation")
