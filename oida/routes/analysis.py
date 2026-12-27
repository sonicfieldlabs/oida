"""Explicit, bounded local analysis. No listening or memory writes by judges."""

import base64
import math
from pathlib import Path
import tempfile
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
import soundfile as sf

from akousmata_app.acoustic import api
from oida.routes.processing import Handoff, process
from oida.gateway import decision_first_refusal
from oida.operation_control import checkpoint
from oida.specialists.runtime import digest


class Judge(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    asset_id: str | None = Field(None, max_length=150)
    audio_path: str | None = Field(None, max_length=2048)
    wav_base64: str | None = Field(None, max_length=6_000_000)
    source_type: Literal["generated", "file"] = "file"
    operation_id: str | None = Field(None, pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    model_id: str | None = Field(None, max_length=120)
    consent_granted: bool = Field(default=False, strict=True)


class Aesthetics(Judge):
    prompt: str | None = Field(None, min_length=1, max_length=500)


class SpeechQuality(Judge):
    threshold: float | None = Field(None, ge=0, le=5)
    reference_asset_id: str | None = Field(None, max_length=150)
    aligned: bool = False
    metrics: list[Literal["snr", "si_sdr"]] = Field(default_factory=list, max_length=2)


def reference_metrics(path, reference, metrics):
    import numpy as np

    info, ref = sf.info(path), sf.info(reference)
    if (info.frames, info.samplerate, info.channels) != (ref.frames, ref.samplerate, ref.channels):
        raise HTTPException(
            422, "An aligned reference with matching duration, channels and rate is required"
        )
    x, _ = sf.read(path, always_2d=True)
    y, _ = sf.read(reference, always_2d=True)
    if not np.isfinite(x).all() or not np.isfinite(y).all() or not np.any(y):
        raise HTTPException(422, "Invalid reference or candidate")
    result = {}
    for metric in metrics:
        a, b = x, y
        if metric == "si_sdr":
            a, b = x - x.mean(axis=0), y - y.mean(axis=0)
            b = b * (np.sum(a * b) / max(np.sum(b * b), 1e-30))
        power, error = np.sum(b * b), np.sum((a - b) ** 2)
        result[metric] = 10 * math.log10(power / error) if power > 0 and error > 0 else None
    return result


def _source(req, temp):
    if sum(bool(i) for i in (req.asset_id, req.audio_path, req.wav_base64)) != 1:
        raise HTTPException(422, "Supply one eligible asset or bounded WAV")
    if req.wav_base64:
        path = Path(temp) / "excerpt.wav"
        path.write_bytes(base64.b64decode(req.wav_base64, validate=True))
        if sf.info(path).format != "WAV":
            raise HTTPException(422, "Expected a WAV excerpt")
        return path, None
    service = api.service()
    aid = service.resolve(asset_id=req.asset_id, audio_path=req.audio_path)
    asset = service.catalog.inventory().get(aid)
    if not asset:
        raise HTTPException(403, "Source unavailable or restricted")
    return Path(asset["path"]), asset


def _current(asset):
    if (
        asset
        and api.service().catalog.inventory().get(asset["id"], {}).get("sha256") != asset["sha256"]
    ):
        raise HTTPException(423, "Source eligibility changed")


def _similarity(path, duration, prompt, mock):
    runtime = api.service("mock" if mock else "clap-local").runtime
    values = runtime.encode([dict(text=prompt), dict(path=str(path), seconds=duration)], checkpoint)
    a, b = [v["embedding"]["vector"] for v in values]
    return dict(
        cosine=sum(x * y for x, y in zip(a, b, strict=True)) / (math.hypot(*a) * math.hypot(*b)),
        space=runtime.space,
        text=values[0]["receipt"],
    )


def build_router(
    specialists, operations, covenant_store, preflight, broadcaster=None, *, state=None
):
    router = APIRouter(dependencies=[Depends(api.same_origin)])

    def guard(source, seconds, retain=False, consent=False, speech=False):
        preflight(source, seconds, None, retain, consent)
        checker = covenant_store.engine()
        if checker and (
            checker.refuse_missing_consent(consent_granted=consent)
            or checker.covenant.rules_for("ignore")
            or checker.covenant.rules_for("do_not_reveal")
            or (speech and checker.forbids_speech())
        ):
            raise HTTPException(423, "Analysis withheld by the active covenant")
        return checker

    @router.post("/process/handoff")
    def handoff(req:Handoff):
        return process(req,guard,covenant_store,state.listen_derivative)

    @router.post("/embeddings/index")
    def index(body: api.Backfill):
        bound = (
            body.end_seconds - body.start_seconds
            if body.end_seconds is not None and body.start_seconds is not None
            else 120
        )

        def recheck():
            guard("file", bound, retain=True)

        recheck()
        return api.call("start", **body.model_dump(), permission_check=recheck)

    @router.post("/embeddings/search")
    def search(body: api.Query):
        guard("file", None, retain=bool(body.text))
        return api.query(body)

    @router.post("/embeddings/cluster")
    def cluster(body: api.Cluster):
        guard("file", None)
        return api.cluster(body)

    @router.get("/embeddings/status")
    def status(model_id: str | None = None, catalog_only: bool = False):
        return api.discovery(model_id) if catalog_only else api.status(model_id)

    @router.post("/embeddings/jobs/{job_id}/cancel")
    def cancel(job_id: str, model_id: str | None = None):
        return api.cancel(job_id, model_id)

    def judge(req, task, tmp):
        speech = task == "speech_quality"

        source_type = req.source_type

        def check(seconds=None):
            return guard(source_type, seconds, consent=req.consent_granted, speech=speech)

        try:
            check()
            path, asset = _source(req, tmp)
            if asset and asset.get("generated"):
                source_type = "generated"
            info = sf.info(path)
            if not 0 < info.duration <= 10 or info.samplerate > 384000 or info.channels > 8:
                raise HTTPException(422, "Choose an excerpt of at most ten seconds")
            checker = check(info.duration)
        except HTTPException as exc:
            checker = covenant_store.engine()
            if exc.status_code != 423 or not checker:
                raise
            return decision_first_refusal(
                perception_path="oida_owned",
                source_type=req.source_type,
                refusal=str(exc.detail),
                covenant_engine=checker,
                remember=False,
            )
        source = digest(path)
        if asset and asset["sha256"] != source:
            raise HTTPException(409, "Source changed")
        mock = req.model_id == "mock"
        result = dict(
            source_sha256=source,
            mock=mock,
            task=task,
            authoritative=False,
            duration_seconds=info.duration,
            operation_id=req.operation_id,
        )
        if speech and req.metrics:
            ref = api.service().catalog.inventory().get(req.reference_asset_id)
            if not ref or not req.aligned or digest(ref["path"]) != ref["sha256"]:
                raise HTTPException(422, "Confirm an eligible aligned reference before comparison")
            result["reference_sha256"] = ref["sha256"]
            result["metrics_db"] = reference_metrics(path, ref["path"], req.metrics)
            _current(ref)
        if mock:
            axes = ("sig", "bak", "ovrl") if speech else ("PQ", "PC", "CE", "CU")
            rows = [{key: int(source[i : i + 2], 16) / 64 for i, key in enumerate(axes)}]
            result.update(
                model_id="mock", status="complete", limitations=["Synthetic fixture values only"]
            )
        else:
            (response,) = specialists.execute(
                path,
                [task],
                asset_id="sha256:" + source,
                covenant=checker,
                source_sha256=source,
                deployments={task: req.model_id} if req.model_id else {},
            )
            if response["status"] != "complete":
                raise HTTPException(409, "Requested specialist unavailable or withheld")
            evidence = response["evidence"]
            rows = evidence["result"]["hypotheses"]
            result.update(
                model_id=evidence["deployment_id"],
                revision=evidence["model_revision"],
                status=evidence["result"]["status"],
                limitations=evidence["limitations"],
                peak_memory_mib=response["peak_memory_mib"],
                view=evidence["view"],
            )
        result["scores"] = rows
        if speech:
            result["policy"] = dict(
                version="speech-triage/v1",
                calibration="uncalibrated-raw-p835",
                threshold=req.threshold,
                domain="speech",
            )
            result["recommendation"] = (
                "undetermined"
                if mock or not rows or req.threshold is None
                else "review_enhancement"
                if min(r["ovrl"] for r in rows) < req.threshold
                else "direct"
            )
        elif req.prompt:
            try:
                result["prompt_similarity"] = _similarity(path, info.duration, req.prompt, mock)
            except (ValueError, RuntimeError, OSError):
                result["prompt_similarity"] = {"status": "unavailable"}
        check(info.duration)
        _current(asset)
        if digest(path) != source:
            raise HTTPException(409, "Source changed during judging")
        return result

    def run(req, task):
        def notify(state):
            if broadcaster:
                broadcaster.publish(
                    "analysis", {"task": task, "operation_id": req.operation_id, "state": state}
                )

        def execute():
            notify("running")
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    return judge(req, task, tmp)
            except (ValueError, sf.LibsndfileError, OSError) as exc:
                raise HTTPException(422, "Invalid or unavailable audio excerpt") from exc
            finally:
                notify("settled")

        return operations.run(req.operation_id, execute)

    if state is not None:
        state.speech_quality_gate = lambda req: run(req, "speech_quality")

    @router.post("/judge/aesthetics")
    def aesthetics(req: Aesthetics):
        return run(req, "aesthetics")

    @router.post("/judge/speech-quality")
    def speech(req: SpeechQuality):
        return run(req, "speech_quality")

    return router
