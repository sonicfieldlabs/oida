"""Opt-in owner service. No discovery, login or home creation at import or startup."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from . import antigravity, codex
from .contracts import (
    MODELS,
    REVISION,
    TRANSPORTS,
    VERSIONS,
    Challenge,
    ListeningRequest,
    Packet,
    Refusal,
    Stopped,
    Target,
    decode,
    digest,
    instructions,
    report,
    require,
    synthetic_probe,
)
from .isolation import Settings, isolated
from .ledger import Ledger
from .protocol import Deadline, Wire


def _never():
    return False


def _issue(exc, submitted=False):
    if isinstance(exc, Stopped):
        return str(exc), str(exc)
    if isinstance(exc, Refusal):
        code = str(exc)
        if code in ("interrupted", "cancelled"):
            return "cancelled", code
        return ("failed" if submitted else "refused"), code
    if isinstance(exc, ValueError):
        return ("failed", "malformed_report") if submitted else ("refused", "invalid_request")
    return "failed", "transport_unavailable"


def _authorize(callback, request):
    try:
        granted = callback(request)
    except Exception:
        granted = False
    require(granted is True, "owner_denied")


class AgentListening:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.ledger = Ledger(self.root)

    def status(self) -> dict:
        """Local operator configuration, never a claim about live availability."""
        enabled, models, errors = [], [], {}
        for harness in MODELS:
            try:
                settings = Settings.read(self.root, harness)
                approved = list(self.ledger.approved(settings, harness))
                enabled.append(harness)
                for row, _ in approved:
                    target = dict(row, qualified=True)
                    if target not in models:
                        models.append(target)
            except Exception as exc:
                errors[harness] = _issue(exc)[1]
        return {
            "status": "ready" if enabled else "disabled",
            "error": None if enabled else "disabled",
            "enabled": enabled,
            "errors": errors,
            "models": models,
            "live": False,
        }

    def _deadline(self, harness, settings, cancelled):
        def revoked():
            try:
                return cancelled() or Settings.read(self.root, harness) != settings
            except Exception:
                return True

        return Deadline(time.monotonic() + settings.deadline_seconds, revoked)

    def discover(self, harness: str, *, cancelled: Callable[[], bool] = _never) -> dict:
        try:
            settings = Settings.read(self.root, harness)
            check = self._deadline(harness, settings, cancelled)
            check()
            with isolated(harness, settings, None, check) as (process, cwd, revision):
                wire = Wire(process, check, acp=harness == "antigravity")
                if harness == "codex":
                    rows = codex.discover(wire, cwd, settings, revision)
                else:
                    session = antigravity.Session(wire)
                    rows = session.discover(cwd, settings, revision)
                    session.close()
                require(settings.revision(harness) == revision, "login_changed")
            check()
            approved = [row for row, _ in self.ledger.approved(settings, harness)]
            return {
                "status": "ready",
                "error": None,
                "live": True,
                "models": [dict(row, qualified=row in approved) for row in rows],
            }
        except Exception as exc:
            status, error = _issue(exc)
            return {"status": status, "error": error, "models": []}

    def listen(
        self,
        request: ListeningRequest | dict,
        wav: bytes,
        *,
        authorize: Callable[[ListeningRequest], bool],
        cancelled: Callable[[], bool] = _never,
    ) -> dict:
        return self._run(request, wav, authorize, cancelled, None)

    def probe(
        self,
        target: Target | dict,
        operation: str,
        *,
        allow_synthetic_audio: bool = False,
        cancelled: Callable[[], bool] = _never,
    ) -> dict:
        """Local operator only. A challenge can never carry an arbitrary input."""
        try:
            require(allow_synthetic_audio is True, "synthetic_grant_required")
            chosen = Target.model_validate(target)
            wav, expected = synthetic_probe()
            request = ListeningRequest(
                **chosen.model_dump(),
                operation=operation,
                source_id="synthetic",
                bus_id="calibration",
                source_sha256=digest(wav),
                allow_external_audio=True,
                allow_speech=True,
            )
        except Exception as exc:
            status, error = _issue(exc)
            return dict(status=status, error=error, receipt={}, report=None)
        return self._run(request, wav, lambda req: req == request, cancelled, expected)

    def _run(self, request, wav, authorize, cancelled, expected):
        with ExitStack() as stack:
            return self._dispatch(stack, request, wav, authorize, cancelled, expected)

    def _dispatch(self, stack, request, wav, authorize, cancelled, expected):
        started = time.monotonic()
        claimed = False
        answer = None
        receipt = {
            "contract": REVISION,
            "submitted": False,
            "delivery": "not_sent",
            "reservation": "none",
            "usage": None,
        }
        try:
            request = ListeningRequest.model_validate(request)
            harness = request.harness
            settings = Settings.read(self.root, harness)
            check = self._deadline(harness, settings, cancelled)
            check()
            request.check_grants()
            packet = Packet.prepare(wav, request.source_sha256)
            _authorize(authorize, request)
            probe = expected is not None
            target = request.target()
            if not probe:
                operation = next(
                    (op for row, op in self.ledger.approved(settings, harness) if row == target),
                    None,
                )
                require(operation, "unqualified_target")
                receipt["qualification"] = operation
            receipt.update(
                operation=request.operation,
                requested=target,
                transport=TRANSPORTS[harness],
                version=VERSIONS[harness],
                billing="subscription",
                effort=request.effort,
                reserved_tokens=settings.tokens_per_turn,
                audio=packet.evidence,
                audio_ms=packet.audio_ms,
                binding_sha256=digest(json.dumps([request.source_id, request.bus_id]).encode()),
                includes_focus=bool(request.focus_question),
                includes_identity=bool(request.identity),
                includes_memory=bool(request.memory),
                probe=probe,
                identity_sha256=digest(request.identity.encode()) if request.identity else None,
            )
            self.ledger.claim(request, settings, packet)
            claimed = True
            stack.enter_context(self.ledger.lease(harness))
            check()
            with isolated(harness, settings, request.effort, check) as (process, cwd, revision):
                wire = Wire(process, check, acp=harness == "antigravity")
                session = None
                if probe:
                    receipt["installation"] = settings.deployment(harness, revision)
                if harness == "codex":
                    choices = codex.discover(wire, cwd, settings, revision)
                else:
                    session = antigravity.Session(wire)
                    choices = session.discover(cwd, settings, revision)
                require(target in choices, "target_unavailable")
                task, schema = instructions(request, probe)

                def submit():
                    check()
                    require(not receipt["submitted"], "operation_replayed")
                    require(settings.revision(harness) == revision, "login_changed")
                    _authorize(authorize, request)
                    check()
                    pending = dict(
                        receipt, submitted=True, delivery="attempted", reservation="pending"
                    )
                    self.ledger.reserve(request, settings, packet, pending)
                    receipt.update(pending)
                    check()

                if session:
                    text = session.listen(request, packet, task, schema, receipt, submit)
                    session.close()
                else:
                    text = codex.listen(wire, request, packet, task, schema, receipt, submit)
                require(settings.revision(harness) == revision, "login_changed")
            check()
            require(
                receipt["submitted"] and receipt.get("completion") in ("completed", "end_turn"),
                "unconfirmed_submission",
            )
            require(
                receipt.get("usage") and receipt["usage"]["totalTokens"] > 0, "usage_unconfirmed"
            )
            require(
                receipt["usage"]["totalTokens"] <= settings.tokens_per_turn, "reservation_exceeded"
            )
            if probe:
                require(
                    len(text) <= 1024
                    and Challenge.model_validate(decode(text)).sequence == expected,
                    "probe_mismatch",
                )
                receipt["probe_verified"] = True
            else:
                answer = report(request, packet, text)
            _authorize(authorize, request)
            check()
            status, error = "completed", None
        except (Exception, KeyboardInterrupt) as exc:
            if isinstance(exc, KeyboardInterrupt):
                exc = Stopped("cancelled")
            status, error = _issue(exc, receipt["submitted"])
            answer = None
        receipt.update(
            status=status, error=error, elapsed_ms=round((time.monotonic() - started) * 1000)
        )
        if claimed:
            try:
                self.ledger.finish(receipt)
            except Exception:
                status, error, answer = "failed", "settlement_unconfirmed", None
                receipt.update(status=status, error=error, reservation="unknown")
        return dict(status=status, error=error, report=answer, receipt=receipt)
