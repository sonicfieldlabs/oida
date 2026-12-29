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

from .contracts import validate_auditum_projection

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
    from akousmata_app.auditum_io import resolve_auditum_media
    from akousmata_app.records import resolve_audio_path

    rid = record["akousma_id"]
    if store.forgotten(rid) or record.get("provenance", {}).get("consent_status") == "restricted":
        return None
    path = resolve_audio_path(store, record, store_only=True, verify=True)
    if path is None:
        return None
    # Forgetting an archive can leave a materialized object behind. Consult
    # the durable deletion link even when the archive index no longer lists it.
    if store.conn.execute(
        """SELECT 1 FROM store_changes AS c JOIN forgetting_receipts AS f
           ON f.akousma_id = c.genesis_id
           WHERE c.event = 'forget_archive' AND c.akousma_id = ? LIMIT 1""", (rid,),
    ).fetchone():
        return None
    # Recheck current host grants for imported media even after materialization.
    for archive in store.list_auditums(akousma_id=rid, is_sfl_akousma=True, limit=-1):
        media = next((m for m in archive["media"] if m.get("sha256") == path.stem), None)
        if media is None:
            return None
        try:
            resolve_auditum_media(store, archive["genesis_id"], media["id"])
        except (KeyError, ValueError, OSError):
            return None
    return path


def _effective(store, akousma_id: str, *, base: dict[str, Any] | None = None) -> dict[str, Any] | None:
    from akousmata_app.records import effective_record

    return effective_record(store, akousma_id, base=base)


def _ref(store, akousma_id: str) -> dict[str, Any]:
    record = _effective(store, akousma_id)
    if record is None:
        return {"akousma_id": akousma_id, "summary": "(missing record)", "missing": True}
    return {"akousma_id": akousma_id, "summary": summary_line(record), "missing": False}


def build_akousmata_router(preflight, *, covenant_store=None):
    from fastapi import APIRouter, Body, HTTPException, Query
    from fastapi.responses import FileResponse, Response, StreamingResponse

    from akousmata_app.records import _effective_related, effective_tags
    from akousmata_app.records import list_records as effective_records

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
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        store = _store()
        try:
            found = effective_records(
                store, app=app, origin=origin, tag=tag, text=text,
                limit=max(1, min(limit, 500)), offset=offset,
            )
            return {"records": [card(r) for r in found]}
        finally:
            store.close()

    @router.get("/tags")
    def tags() -> dict[str, Any]:
        store = _store()
        try:
            return {"tags": effective_tags(store)}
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
            overlays = akousma.topological_overlays(store.list_overlays(akousma_id))
            canonical_sha256 = (
                store.record_sha256(akousma_id)
                if hasattr(store, "record_sha256")
                else None
            )
            related = _effective_related(store, akousma_id)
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
    def export_auditum_route(
        body: dict = Body(...),
        format: str = Query(default="json"),
    ):
        import base64
        import re
        from .auditum_retention import AuditumCandidate
        from .listening_bundles import export_auditum_passes, export_projection

        if format not in ("json", "binary"):
            raise HTTPException(status_code=400, detail="format must be 'json' or 'binary'")
        try:
            selectors = set(body) & {"akousma_id", "selections"}
            if len(selectors) != 1:
                raise ValueError("Expected either akousma_id or selections")
            selector = selectors.pop()
            selected = body.pop(selector)
            if format == "binary" and selector != "akousma_id":
                raise ValueError("Binary export supports a single akousma_id only")
            if selector == "akousma_id" and not isinstance(selected, str):
                raise ValueError("Expected akousma_id string")
            unknown = set(body) - {
                "projection", "include_audio", "media_release_audience",
                "media_release_authority", "media_release_basis", "strip_audiences", "authority",
            }
            if unknown:
                raise ValueError(f"Unsupported fields: {', '.join(sorted(unknown))}")
            body.setdefault("projection", "redacted")
            body.setdefault("include_audio", False)
            preflight("file", None, None, False)
            # Media approvals must remain provisional until every archive passes.
            with _store() as store, store.write_transaction():
                if selector == "selections":
                    exported = export_auditum_passes(
                        store, selected, covenant_store=covenant_store, **body,
                    )
                    for item in exported.get("archives") or []:
                        raw = base64.b64decode(item["archive_base64"], validate=True)
                        preflight("file", None, None, False, auditum_candidate=AuditumCandidate(raw))
                    return exported
                result = export_projection(
                    store, selected, covenant_store=covenant_store, **body,
                )
                raw_bytes = result.pop("archive_bytes", b"")
                preflight("file", None, None, False, auditum_candidate=AuditumCandidate(raw_bytes))
                if format == "binary":
                    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", str(result["akousma_id"])).strip("-.") or "archive"
                    return Response(
                        content=raw_bytes,
                        media_type="application/vnd.auditum+zip",
                        headers={
                            "Cache-Control": "no-store",
                            "Content-Disposition": f'attachment; filename="{safe_name}-{result["projection"]}.auditum"',
                            "X-Auditum-Contract": str(result.get("contract") or ""),
                            "X-Auditum-Akousma-Id": str(result["akousma_id"]),
                            "X-Auditum-Genesis-Id": str(result["genesis_id"]),
                            "X-Auditum-Projection": str(result["projection"]),
                            "X-Auditum-SHA256": str(result["sha256"]),
                            "Content-Length": str(len(raw_bytes)),
                        },
                    )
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
        audience: str | None = Query(default=None, min_length=1, max_length=256),
    ):
        import base64
        import json
        from akousmata_app.auditum_io import MAX_AUDITUM_IMPORT_BYTES
        from .auditum_retention import AuditumCandidate
        from .listening_bundles import receive_auditum

        content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        raw_body = bytearray()
        max_wire = (
            MAX_AUDITUM_IMPORT_BYTES * 4 // 3 + 4096
            if content_type in ("application/json", "")
            else MAX_AUDITUM_IMPORT_BYTES
        )
        async for chunk in request.stream():
            if len(raw_body) + len(chunk) > max_wire:
                raise HTTPException(status_code=413, detail="Auditum import payload exceeds size limit")
            raw_body.extend(chunk)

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
                verify_sigs = parsed.get("verify_signatures", verify_signatures)
                do_import = parsed.get("import_akousma", import_akousma)
                if not isinstance(verify_sigs, bool) or not isinstance(do_import, bool):
                    raise ValueError("verify_signatures and import_akousma must be JSON booleans")
            elif content_type in ("application/vnd.auditum+zip", "application/octet-stream"):
                payload = bytes(raw_body)
                verify_sigs = verify_signatures
                do_import = import_akousma
            else:
                raise ValueError(f"Unsupported Content-Type for Auditum import: {content_type}")

            if len(payload) > MAX_AUDITUM_IMPORT_BYTES:
                raise HTTPException(status_code=413, detail="Auditum import payload exceeds size limit")
            preflight("file", None, None, True, auditum_candidate=AuditumCandidate(payload))
            with _store() as store:
                return receive_auditum(
                    store,
                    payload,
                    verify_signatures=verify_sigs,
                    import_akousma=do_import,
                    audience=audience,
                )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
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
            if projection is not None:
                validate_auditum_projection(projection)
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
    def inspect_auditum_route(
        genesis_id: str,
        audience: str | None = Query(default=None, min_length=1, max_length=256),
    ):
        from urllib.parse import urlencode
        from akousmata_app.auditum_io import inspect_auditum

        try:
            with _store() as store:
                found = inspect_auditum(store, genesis_id, audience=audience)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if found is None:
            raise HTTPException(status_code=404, detail=f"auditum not found: {genesis_id}")
        for item in found.get("media") or []:
            if isinstance(item, dict) and item.get("playable") and isinstance(item.get("id"), str):
                url = f"/akousmata/auditum/{genesis_id}/media/{item['id']}"
                if audience is not None:
                    url += "?" + urlencode({"audience": audience})
                item["media_url"] = url
        return found

    @router.get("/auditum/{genesis_id}/media/{media_id}")
    def auditum_media_route(
        genesis_id: str,
        media_id: str,
        request: FastAPIRequest,
        audience: str | None = Query(default=None, min_length=1, max_length=256),
    ):
        from akousmata_app.auditum_io import resolve_auditum_media
        from akousmata_app.server import _iter_file_slice, _parse_byte_range

        try:
            with _store() as store:
                resolved = resolve_auditum_media(
                    store, genesis_id, media_id, audience=audience,
                )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        total = resolved["byte_length"]
        base_headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
            "ETag": f'"sha256:{resolved["sha256"]}"',
            "X-Auditum-Media-Aligned-64": "true" if resolved["aligned_64"] else "false",
        }
        range_header = request.headers.get("range")
        if range_header is not None:
            ranges = (
                request.headers.getlist("range")
                if hasattr(request.headers, "getlist")
                else [range_header]
            )
            parsed_range = _parse_byte_range(range_header, total) if len(ranges) == 1 else None
            if parsed_range is None:
                return Response(
                    status_code=416,
                    headers={**base_headers, "Content-Range": f"bytes */{total}"},
                )
            start, end = parsed_range
            length = end - start + 1
            return StreamingResponse(
                _iter_file_slice(resolved["archive_path"], resolved["data_start"] + start, length),
                status_code=206,
                media_type=resolved["mime"],
                headers={
                    **base_headers,
                    "Content-Range": f"bytes {start}-{end}/{total}",
                    "Content-Length": str(length),
                },
            )

        return StreamingResponse(
            _iter_file_slice(resolved["archive_path"], resolved["data_start"], total),
            status_code=200,
            media_type=resolved["mime"],
            headers={
                **base_headers,
                "Content-Length": str(total),
            },
        )

    @router.get("/auditum/{genesis_id}/similar")
    def similar_auditum_route(genesis_id: str, limit: int = Query(default=10, ge=1, le=50)):
        from akousmata_app.similar import similar_auditum

        try:
            with _store() as store:
                return {"similar": similar_auditum(store, genesis_id, limit=limit)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return router
