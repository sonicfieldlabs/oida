"""Cooperative cancellation with a durable, minimal receipt and commit fence."""
from contextlib import contextmanager
from contextvars import ContextVar
import threading
import re
import time

from fastapi import HTTPException
from oida.contracts import now_iso

_current = ContextVar('oida_operation', default=None)


class OperationCancelled(HTTPException):
    def __init__(self, detail='operation cancelled; late output discarded'):
        super().__init__(409, detail)


class DeadlineReached(OperationCancelled):
    """The caller's deadline passed. Work stops at the next checkpoint, or inside a model
    generation that honours it, and any partial output is discarded."""

    def __init__(self, detail='operation deadline reached; partial output discarded'):
        super().__init__(detail)


class Control:
    def __init__(self, *, event=None, lock=None, recheck=None, on_seal=None, identifier=None, deadline_at=None):
        self.identifier = identifier
        self.event = event if event is not None else threading.Event()
        self.lock = lock if lock is not None else threading.RLock()
        self.recheck = recheck
        self.on_seal = on_seal
        self.sealed = False
        self.deadline_at = deadline_at

    def check(self, *, seal=False):
        with self.lock:
            if self.sealed:
                return
            if self.event.is_set():
                raise OperationCancelled()
            if self.deadline_at is not None and time.time() >= self.deadline_at:
                raise DeadlineReached()
            if self.recheck:
                self.recheck()
            if seal and not self.sealed:
                if self.on_seal:
                    self.on_seal()
                self.sealed = True

    def cancel(self):
        with self.lock:
            if self.sealed:
                return False
            self.event.set()
            return True


@contextmanager
def controlled(control):
    token = _current.set(control)
    try:
        control.check()
        yield
    finally:
        _current.reset(token)


def checkpoint(*, seal=False):
    control = _current.get()
    if control is not None:
        control.check(seal=seal)


def current_operation_id():
    control = _current.get()
    return control.identifier if control is not None else None


def current_deadline():
    """The epoch-seconds deadline of the operation this code runs under, or None."""
    control = _current.get()
    return control.deadline_at if control is not None else None


def remaining_timeout(default):
    control = _current.get()
    if control is None or control.deadline_at is None:
        return default
    control.check()
    remaining = control.deadline_at - time.time()
    if remaining < 1:
        raise DeadlineReached()
    return min(default, remaining)


class Operations:
    def __init__(self, journal):
        self.journal = journal
        self.lock = threading.RLock()
        self.active = {}
        cursor = 0
        pending = []
        boundary = None
        while True:
            page = journal.snapshots(after=cursor, producer_id=journal.producer_id, at=boundary)
            boundary = page["high_water_sequence"]
            for entry in page['snapshots']:
                if entry['kind'] == 'operation' and (entry['payload']['status'] in ('running', 'committing') or entry['payload'].get('execution_state') == 'cancellation_requested'):
                    pending.append(entry['subject_id'])
            if not page['has_more']:
                break
            cursor = page['next_sequence']
        for identifier in pending:
            self.save(identifier, 'interrupted', execution_state='interrupted', worker_settled=None, publication_prevented=None, automatic_replay=False)

    def save(self, identifier, status, **fields):
        defaults = dict(cancellation_requested=False, publication_prevented=False,
                        worker_settled=status in ('complete', 'refused', 'failed'),
                        execution_state='settled' if status in ('complete', 'refused', 'failed') else status,
                        cancellation_mechanism='cooperative publication fence; no hard worker termination guarantee')
        value = dict(contract='oida/operation-receipt/v1', id=identifier,
                     status=status, updated_at=now_iso(), **(defaults | fields))
        self.journal.save('operation', identifier, value)
        return value

    def cancel(self, identifier):
        with self.lock:
            control = self.active.get(identifier)
            if control is None:
                return (self.journal.get('operation', identifier) or {}).get('status') == 'cancelled'
            if not control.cancel():
                return False
            self.save(identifier, 'cancelled', cancellation_requested=True, publication_prevented=True, worker_settled=False, execution_state='cancellation_requested')
            return True

    def close(self):
        with self.lock:
            for identifier in list(self.active):
                self.cancel(identifier)

    def reconcile_commit(self, identifier, verify_and_finish):
        """Settle an inactive publication only after the owner verifies its durable output."""
        with self.lock:
            existing = self.journal.get("operation", identifier)
            if identifier in self.active or (existing and existing["status"] not in {
                "interrupted", "committing", "failed", "complete"
            }):
                raise HTTPException(409, "Operation cannot be reconciled")
            result = verify_and_finish()
            if not existing or existing["status"] != "complete":
                self.save(identifier, "complete", source_sha256=result["source_sha256"])
            return result

    def run(self, identifier, callback, *, recheck=None, deadline_at=None):
        if identifier is None:
            if deadline_at is None:
                return callback()
            # No receipt without an identity, but the deadline still binds the work.
            with controlled(Control(deadline_at=deadline_at, recheck=recheck)):
                return callback()
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', identifier):
            raise HTTPException(400, 'invalid operation id')
        with self.lock:
            existing = self.journal.get('operation', identifier)
            if existing is not None:
                raise HTTPException(409, {'detail': 'operation already exists; inspect receipt', 'receipt': existing})
            control = Control(lock=self.lock, on_seal=lambda: self.save(identifier, 'committing'), identifier=identifier, recheck=recheck, deadline_at=deadline_at)
            self.active[identifier] = control
            self.save(identifier, 'running')
        try:
            with controlled(control):
                result = callback()
                checkpoint(seal=True)
            links = {k: result[k] for k in ('akousma_id', 'source_sha256', 'output_sha256', 'derivation_ref') if result.get(k)}
            if result.get("refusal_category") in {"detector_unavailable", "withhold_speech_privacy"}:
                links["refusal_category"] = result["refusal_category"]
                links["covenant_rules"] = result["route_outcome"]["covenant"]["rules_applied"]
            event = result.get('listening_event') or {}
            if event.get('id'):
                links['event_id'] = event['id']
            outcome = result.get("outcome")
            if outcome == "cancelled":
                self.save(identifier, "cancelled", worker_settled=True, execution_state="settled", **links)
            elif outcome in ("failed", "timeout"):
                self.save(identifier, "failed", **links)
            else:
                self.save(identifier, "refused" if outcome in ("refused", "withheld") else "complete", **links)
            return result
        except DeadlineReached:
            self.save(identifier, 'cancelled', reason='deadline', settlement_reason='deadline', cancellation_requested=False, publication_prevented=True, worker_settled=True, execution_state='settled')
            raise
        except OperationCancelled:
            self.save(identifier, 'cancelled', settlement_reason='cancellation', cancellation_requested=True, publication_prevented=True, worker_settled=True, execution_state='settled')
            raise
        except Exception as exc:
            if control.event.is_set():
                self.save(identifier, "cancelled", settlement_reason="cancellation", cancellation_requested=True, publication_prevented=True, worker_settled=True, execution_state="settled")
                raise OperationCancelled() from exc
            self.save(identifier, 'refused' if isinstance(exc, HTTPException) and exc.status_code in (400,409,423) else 'failed')
            raise
        finally:
            with self.lock:
                self.active.pop(identifier, None)
