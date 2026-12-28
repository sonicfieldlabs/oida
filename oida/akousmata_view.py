"""The akousmata history view inside oída.

The shared store has its own app (the akousmata listening navigator,
github.com/sonicfieldlabs/akousmata); oída embeds the same library view —
list, filter, detail with lineage and kinship, audio playback — natively in
its dashboard instead of launching the external app. Card shapes stay
compatible with the navigator's. Oída normally writes memories through its
listen flow and the germ bridge; the embedded list also supports the small
rename/forget operations exposed by its contextual menus.

Lazy on the ``akousma`` package like the germ bridge: oída boots without it
and these routes degrade to 503.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

try:
    from fastapi import Request as FastAPIRequest
except ModuleNotFoundError:  # pragma: no cover - environment-dependent
    FastAPIRequest = Any  # type: ignore[misc, assignment]


def _akousma():
    try:
        import akousma
    except ModuleNotFoundError as exc:  # pragma: no cover - environment-dependent
        raise RuntimeError(
            "the 'akousma' package is not installed; "
            "pip install -e <SFL>/earworm/packages/py-akousma"
        ) from exc
    return akousma


def summary_line(record: dict[str, Any]) -> str:
    summary = record.get("summary")
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    for entry in (record.get("listening") or {}).values():
        if isinstance(entry, dict):
            text = entry.get("summary")
            if isinstance(text, str) and text.strip():
                return text.strip()
            payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
            for key in ("caption", "summary", "brief", "main_reading", "notes"):
                value = payload.get(key) if isinstance(payload, dict) else None
                if isinstance(value, str) and value.strip():
                    return value.strip()
    prompt = (record.get("lineage") or {}).get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        return prompt.strip()
    return ", ".join(str(t) for t in record.get("tags") or []) or "(no summary)"


def card(record: dict[str, Any]) -> dict[str, Any]:
    provenance = record.get("provenance") or {}
    audio = record.get("audio") or {}
    lineage = record.get("lineage") or {}
    oida_listen = (record.get("listening") or {}).get("oida.listen") or {}
    payload = oida_listen.get("payload") if isinstance(oida_listen, dict) and isinstance(oida_listen.get("payload"), dict) else oida_listen
    event_id = payload.get("event_id") if isinstance(payload, dict) else None
    return {
        "akousma_id": record["akousma_id"],
        "created_at": record.get("created_at"),
        "summary": summary_line(record),
        "tags": list(record.get("tags") or []),
        "originating_app": provenance.get("originating_app"),
        "origin": provenance.get("origin"),
        "source_type": provenance.get("source_type"),
        "duration_seconds": audio.get("duration_seconds"),
        "has_audio": bool(audio.get("uri")),
        "parent_count": len(lineage.get("parent_akousma_ids") or []),
        "relation_count": len(lineage.get("relations") or []),
        "session_id": record.get("session_id"),
        "event_id": event_id,
    }


def _resolve_audio(store, record: dict[str, Any]) -> Path | None:
    if "oida.spectral" in record.get("extensions", {}):
        # A retained source may still exist while its grant denies playback.
        from akousmata_app.records import resolve_audio_path

        return resolve_audio_path(store, record, store_only=True)
    uri = str((record.get("audio") or {}).get("uri") or "")
    if uri.startswith("akousmata://"):
        path = store.resolve_uri(uri)
        return path if path is not None and path.exists() else None
    if uri.startswith("file://"):
        path = Path(uri[7:])
        return path if path.exists() else None
    if uri and Path(uri).expanduser().exists():
        return Path(uri).expanduser()
    return None


def _effective(store, akousma_id: str, *, base: dict[str, Any] | None = None) -> dict[str, Any] | None:
    try:
        from akousmata_app.records import effective_record as _nav_effective

        return _nav_effective(store, akousma_id, base=base)
    except Exception:
        pass
    if hasattr(store, "effective_record"):
        return store.effective_record(akousma_id)
    return base if base is not None else store.get(akousma_id)


def _sorted_overlays(store, akousma_id: str) -> list[dict[str, Any]]:
    if not hasattr(store, "list_overlays"):
        return []
    overlays = store.list_overlays(akousma_id)
    try:
        from akousmata_app.records import _topo_sort_overlays

        return _topo_sort_overlays(overlays)
    except Exception:
        return overlays


def _ref(store, akousma_id: str) -> dict[str, Any]:
    record = _effective(store, akousma_id)
    if record is None:
        return {"akousma_id": akousma_id, "summary": "(missing record)", "missing": True}
    return {"akousma_id": akousma_id, "summary": summary_line(record), "missing": False}


def build_akousmata_router():
    from fastapi import APIRouter, Body, HTTPException, Query
    from fastapi.responses import FileResponse

    akousma = _akousma()
    router = APIRouter(prefix="/akousmata", tags=["akousmata"])

    def _store():
        return akousma.AkousmataStore()

    @router.get("/records")
    def list_records(
        app: str | None = None,
        origin: str | None = None,
        tag: str | None = None,
        text: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        store = _store()
        try:
            try:
                found = store.query(originating_app=app, origin=origin, tag=tag, text=text, limit=max(1, min(limit, 500)))
            except TypeError:  # pre-v0.2 store without tag/text filters
                found = store.query(originating_app=app, origin=origin, limit=max(1, min(limit, 500)))
            return {
                "records": [
                    card(_effective(store, r["akousma_id"], base=r) or r)
                    for r in found
                ]
            }
        finally:
            store.close()

    @router.get("/tags")
    def tags() -> dict[str, Any]:
        store = _store()
        try:
            return {"tags": store.tags() if hasattr(store, "tags") else []}
        finally:
            store.close()

    @router.get("/records/{akousma_id}")
    def detail(akousma_id: str) -> dict[str, Any]:
        store = _store()
        try:
            base = store.get(akousma_id)
            if base is None:
                raise HTTPException(status_code=404, detail=f"akousma not found: {akousma_id}")
            record = _effective(store, akousma_id, base=base) or base
            overlays = _sorted_overlays(store, akousma_id)
            canonical_sha256 = (
                store.record_sha256(akousma_id)
                if hasattr(store, "record_sha256")
                else None
            )
            related = store.related(akousma_id) if hasattr(store, "related") else []
            return {
                "record": record,
                "summary": summary_line(record),
                "overlays": overlays,
                "overlay_count": len(overlays),
                "canonical_record_sha256": canonical_sha256,
                "parents": [_ref(store, pid) for pid in store.parents(akousma_id)],
                "children": [_ref(store, cid) for cid in store.children(akousma_id)],
                "related": [
                    {**link, "summary": _ref(store, link.get("akousma_id", ""))["summary"]}
                    for link in related
                ],
                "audio_available": _resolve_audio(store, base) is not None,
            }
        finally:
            store.close()

    @router.patch("/records/{akousma_id}")
    def rename(akousma_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        summary = str(body.get("summary") or body.get("title") or "").strip()
        if not summary:
            raise HTTPException(status_code=400, detail="memory name cannot be empty")
        if len(summary) > 160:
            raise HTTPException(status_code=400, detail="memory name must be 160 characters or fewer")
        store = _store()
        try:
            base = store.get(akousma_id)
            if base is None:
                raise HTTPException(status_code=404, detail=f"akousma not found: {akousma_id}")
            overlay = store.append_overlay(
                akousma_id,
                kind="summary_rename",
                payload={"summary": summary},
                actor="oida:akousmata_view",
            )
            effective = _effective(store, akousma_id, base=base) or base
            return {
                "record": card(effective),
                "renamed": True,
                "overlay_id": overlay["overlay_id"],
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            store.close()

    @router.delete("/records/{akousma_id}")
    def forget(akousma_id: str) -> dict[str, Any]:
        store = _store()
        try:
            if not store.forget(akousma_id, delete_audio=False):
                raise HTTPException(status_code=404, detail=f"akousma not found: {akousma_id}")
            return {"akousma_id": akousma_id, "forgotten": True, "audio_deleted": False}
        finally:
            store.close()

    @router.get("/audio/{akousma_id}")
    def audio(akousma_id: str):
        store = _store()
        try:
            record = store.get(akousma_id)
            if record is None:
                raise HTTPException(status_code=404, detail=f"akousma not found: {akousma_id}")
            path = _resolve_audio(store, record)
            if path is None:
                raise HTTPException(status_code=404, detail="no resolvable audio for this memory")
            return FileResponse(path)
        finally:
            store.close()

    @router.post("/bundles/export")
    def export_cached_passes(body: dict):
        from .listening_bundles import package_passes
        try:
            with _store() as store:
                return package_passes(store, body["selections"], disclosure=body.get("disclosure", "private"))
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/bundles/import")
    def import_listening_bundle(body: dict):
        import base64
        from .listening_bundles import receive
        from akousmata_app.bundles import MAX_BYTES
        try:
            if set(body) != {"archive_base64", "supported_contracts"} or len(body["archive_base64"]) > MAX_BYTES * 4 // 3 + 4:
                raise ValueError("Expected bounded archive_base64 and supported_contracts")
            with _store() as store:
                return receive(store, base64.b64decode(body["archive_base64"], validate=True), supported_contracts=body["supported_contracts"])
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/auditum/export")
    def export_auditum_route(body: dict = Body(...)):
        import base64
        from akousmata_app.auditum_io import export_auditum
        from .listening_bundles import export_auditum_passes

        try:
            with _store() as store:
                if "selections" in body:
                    projection = str(body.get("projection") or "redacted")
                    include_audio = bool(body.get("include_audio", False))
                    return export_auditum_passes(
                        store,
                        body["selections"],
                        projection=projection,
                        include_audio=include_audio,
                        media_release_audience=body.get("media_release_audience"),
                        media_release_authority=body.get("media_release_authority"),
                        media_release_basis=body.get("media_release_basis"),
                        strip_audiences=body.get("strip_audiences"),
                        authority=body.get("authority"),
                    )
                if "akousma_id" not in body or not isinstance(body["akousma_id"], str):
                    raise ValueError("Expected akousma_id or selections")
                projection = str(body.get("projection") or "full")
                include_audio = (
                    bool(body["include_audio"])
                    if "include_audio" in body and body["include_audio"] is not None
                    else (projection == "full")
                )
                result = export_auditum(
                    store,
                    body["akousma_id"],
                    projection=projection,
                    include_audio=include_audio,
                    media_release_audience=body.get("media_release_audience"),
                    media_release_authority=body.get("media_release_authority"),
                    media_release_basis=body.get("media_release_basis"),
                    strip_audiences=body.get("strip_audiences"),
                    authority=body.get("authority"),
                )
                raw_bytes = result.pop("archive_bytes", b"")
                result["archive_base64"] = base64.b64encode(raw_bytes).decode("ascii")
                return result
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/auditum/import")
    async def import_auditum_route(
        request: FastAPIRequest,
        verify_signatures: bool = Query(default=False),
        import_akousma: bool = Query(default=False),
    ):
        import base64
        import json
        from akousmata_app.auditum_io import MAX_AUDITUM_IMPORT_BYTES
        from .listening_bundles import receive_auditum

        content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        raw_body = bytearray()
        max_wire = (
            MAX_AUDITUM_IMPORT_BYTES * 4 // 3 + 4096
            if content_type in ("application/json", "")
            else MAX_AUDITUM_IMPORT_BYTES
        )
        async for chunk in request.stream():
            raw_body.extend(chunk)
            if len(raw_body) > max_wire:
                raise HTTPException(status_code=413, detail="Auditum import payload exceeds size limit")

        try:
            if content_type in ("application/json", ""):
                parsed = json.loads(raw_body.decode("utf-8"))
                if not isinstance(parsed, dict) or not isinstance(parsed.get("archive_base64"), str):
                    raise ValueError("Expected JSON object carrying archive_base64")
                unknown = set(parsed) - {"archive_base64", "verify_signatures", "import_akousma"}
                if unknown:
                    raise ValueError(f"Unsupported fields: {', '.join(sorted(unknown))}")
                b64 = parsed["archive_base64"]
                if len(b64) > MAX_AUDITUM_IMPORT_BYTES * 4 // 3 + 4:
                    raise HTTPException(status_code=413, detail="Auditum import payload exceeds size limit")
                payload = base64.b64decode(b64, validate=True)
                verify_sigs = bool(parsed.get("verify_signatures", verify_signatures))
                do_import = bool(parsed.get("import_akousma", import_akousma))
            elif content_type in ("application/vnd.auditum+zip", "application/octet-stream"):
                payload = bytes(raw_body)
                verify_sigs = verify_signatures
                do_import = import_akousma
            else:
                raise ValueError(f"Unsupported Content-Type for Auditum import: {content_type}")

            with _store() as store:
                return receive_auditum(
                    store,
                    payload,
                    verify_signatures=verify_sigs,
                    import_akousma=do_import,
                )
        except HTTPException:
            raise
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/auditum")
    def list_auditum_route(
        profile: str | None = None,
        projection: str | None = None,
        is_sfl_akousma: bool | None = None,
        akousma_id: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ):
        from akousmata_app.auditum_io import list_auditums

        try:
            with _store() as store:
                return list_auditums(
                    store,
                    profile=profile,
                    projection=projection,
                    is_sfl_akousma=is_sfl_akousma,
                    akousma_id=akousma_id,
                    limit=limit,
                    offset=offset,
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/auditum/{genesis_id}")
    def inspect_auditum_route(genesis_id: str):
        from akousmata_app.auditum_io import inspect_auditum

        try:
            with _store() as store:
                found = inspect_auditum(store, genesis_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if found is None:
            raise HTTPException(status_code=404, detail=f"auditum not found: {genesis_id}")
        return found

    return router
