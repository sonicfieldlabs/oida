"""Input and disclosure gates shared by the file, capture and legacy routes."""

from __future__ import annotations

import math
from pathlib import Path
from contextlib import contextmanager

from fastapi import HTTPException

from oida.dsp import audio_info
from oida.reporting import ALL_MOSS_PASSES
from oida.routes.helpers import (
    _chunk_overlap,
    _require_existing_path,
    cleanup_failed_upload,
    save_upload,
)


def measured_seconds(path) -> float:
    return float((audio_info(path) or {}).get("durationSeconds") or 0)


def check_window(checker, seconds: float) -> None:
    limit = checker.max_window_seconds() if checker else None
    if limit is not None and (not math.isfinite(seconds) or not 0 < seconds <= limit):
        raise HTTPException(
            423,
            f"withheld under covenant {checker.covenant.id}: "
            f"the supplied audio must already be bounded to {limit:g} seconds or less",
        )


def check_input(checker, source_type, consent_granted, *, raw_storage=False):
    """Refuse legacy and capture paths that cannot provide protected speech screening."""
    if checker is None:
        return
    refusal = (
        checker.refuse_source(source_type)
        or checker.refuse_quiet_hours()
        or checker.refuse_missing_consent(consent_granted=consent_granted)
        or checker.speech_privacy_rule()
        or (raw_storage and checker.forbids_retention("raw-audio"))
    )
    if refusal:
        raise HTTPException(
            423, f"withheld under covenant {checker.covenant.id}: {refusal}"
        )


def require_current(
    store, admitted, source_type, consent_granted, *, override_name=None
):
    """Recheck the policy at dispatch and publication, including elapsed quiet hours."""
    try:
        current = store.engine(override_name=override_name)
    except FileNotFoundError as exc:
        raise HTTPException(423, "Listening policy is no longer available") from exc
    if (current and current.covenant) != (admitted and admitted.covenant):
        raise HTTPException(
            423, "withheld under current covenant: policy changed during listening"
        )
    if current and (
        current.refuse_source(source_type)
        or current.refuse_quiet_hours()
        or current.refuse_missing_consent(consent_granted=consent_granted)
    ):
        raise HTTPException(
            423, "withheld under current covenant: source no longer permitted"
        )


def dispatch_guard(
    store, admitted, path, source_type, consent_granted, *, override_name=None
):
    """A file replacement or policy change invalidates the original measurement."""

    def stamp():
        try:
            stat = path.stat()
        except OSError as exc:
            raise HTTPException(409, "Admitted audio is no longer available") from exc
        return (
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        )

    initial = stamp()

    def recheck():
        require_current(
            store, admitted, source_type, consent_granted, override_name=override_name
        )
        if stamp() != initial:
            raise HTTPException(409, "Admitted audio changed during listening")
        # RoutedAudioEngine also invokes this as its stop_check. A denied
        # dispatch raises directly so a fallback cannot hear the same input.
        return False

    return recheck


def stream_duration(stream) -> float:
    """Inspect the exact bytes supplied to a detector or upload writer."""
    import soundfile as sf

    try:
        info = sf.info(stream)
        return info.frames / info.samplerate if info.samplerate > 0 else 0
    except (ValueError, RuntimeError, OSError):
        return 0
    finally:
        stream.seek(0)


def save_admitted_upload(ctx, file, source_type: str, consent_granted: bool):
    """Admission for persistent uploads. Recheck the normalized file before releasing it."""
    checker = ctx.covenant_store.engine()
    check_input(checker, source_type, consent_granted, raw_storage=True)
    if ctx.background.config.incognito:
        raise HTTPException(423, "Private listening cannot retain uploads")
    if checker and checker.max_window_seconds() is not None:
        check_window(checker, stream_duration(file.file))
    saved = save_upload(file)
    try:
        require_current(ctx.covenant_store, checker, source_type, consent_granted)
        if ctx.background.config.incognito:
            raise HTTPException(423, "Private listening cannot retain uploads")
        if checker and checker.max_window_seconds() is not None:
            check_window(checker, measured_seconds(saved["path"]))
    except Exception:
        cleanup_failed_upload(Path(saved["raw_path"]))
        raise
    return saved


@contextmanager
def legacy_perception(ctx, req, pass_name=None, *, listening_modes=()):
    """Unstructured results include raw model text that cannot be safely redacted."""
    path = _require_existing_path(req.path)
    checker, passes, _, recheck = ctx.prepare_covenant_perception(
        path,
        source_type="file",
        passes=[pass_name] if pass_name else ALL_MOSS_PASSES,
        consent_granted=req.consent_granted,
    )
    if (
        pass_name
        and checker
        and (
            not passes
            or checker.covenant.rules_for("do_not_reveal")
            or checker.covenant.rules_for("ignore")
        )
    ):
        raise HTTPException(
            423,
            "Unfiltered output withheld. Use the listening gateway for a redacted account.",
        )

    with ctx.engine.request_policy(
        privacy_mode="incognito" if ctx.background.config.incognito else "ephemeral",
        covenant_engine=checker,
        source_type="file",
        stop_check=recheck,
        listening_modes=listening_modes,
    ) as policy:
        yield str(path), checker, passes, policy
        recheck()


def legacy_report(ctx, req, profile, *, command=None):
    from harness.akouo.command import build_harness_output
    from harness.akouo.routing import routing_plan

    plan = None
    modes = ()
    if command is not None:
        if req.mode == "agent-native-listening":
            raise HTTPException(
                400, "Agent-native listening requires its dedicated gateway route"
            )
        plan = routing_plan(
            "audio file",
            command=command,
            evidence_level="metadata_only",
            prompt=req.question or "",
            mode=req.mode,
        )
        modes = tuple(item["mode"] for item in plan["mode_chain"])
    with legacy_perception(ctx, req, listening_modes=modes) as (
        path,
        checker,
        passes,
        policy,
    ):
        report = ctx.server.report(
            ctx.engine,
            path,
            profile,
            passes=passes,
            chunk_seconds=ctx.config.moss_chunk_seconds,
            overlap_seconds=_chunk_overlap(ctx.config),
        )
        perception = ctx.server.report_to_dict(report)
        if checker:
            perception, _ = checker.redact_perception(perception)
        output = None
        if command is not None:
            output = build_harness_output(
                perception,
                command=command,
                mode=req.mode,
                question=req.question,
                planned=plan,
            )
            if checker:
                output, _ = checker.redact_command_output(output)
        return perception, output, policy.listening_identity_block(passes)
