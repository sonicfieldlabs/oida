"""Reasoning settings, providers, credentials, OAuth, budget, audio decisions, and conversation routes."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse

from oida.reasoning.public_api import public_to_settings, settings_to_public
from oida.reasoning.resources import resource_assessment
from oida.reasoning.secrets import SecretPersistenceUnavailable, SecretStoreError
from oida.reasoning.validation import ResponseValidationError
from oida.routes.models import (
    AudioProbeRequest,
    ConversationAskRequest,
    ConversationCommitRequest,
    ReasoningCredentialRequest,
)


def build_router(ctx) -> tuple[APIRouter, dict[str, Any]]:
    router = APIRouter()
    LOGGER = ctx.logger
    audio_settings = ctx.audio_settings
    background = ctx.background
    comparison_events = ctx.comparison_events
    config = ctx.config
    conversation_event = ctx.conversation_event
    conversation_options = ctx.conversation_options
    conversations = ctx.conversations
    engine = ctx.engine
    event_stream_response = ctx.event_stream_response
    html_error_response = ctx.html_error_response
    openrouter_oauth = ctx.openrouter_oauth
    operations = ctx.operations
    perception_role_notes = ctx.perception_role_notes
    reasoning = ctx.reasoning
    reasoning_budget = ctx.reasoning_budget
    reasoning_registry = ctx.reasoning_registry
    reasoning_secrets = ctx.reasoning_secrets
    reasoning_settings = ctx.reasoning_settings
    record_perception_roles = ctx.record_perception_roles
    require_local_admin = ctx.require_local_admin

    @router.get("/reasoning/settings")
    def reasoning_settings_endpoint() -> dict[str, object]:
        try:
            loaded = reasoning_settings.load()
            return {
                **settings_to_public(
                    loaded,
                    incognito=bool(background.config.incognito),
                ),
                "application_notes": list(perception_role_notes),
                "resources": resource_assessment(
                    loaded,
                    resident_mode=config.resident_mode,
                    model_overrides={
                        "instruct": config.instruct_model,
                        "thinking": config.thinking_model,
                    },
                ),
            }
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.put("/reasoning/settings")
    def reasoning_settings_update_endpoint(
        payload: dict[str, Any],
        request: Request,
    ) -> dict[str, object]:
        require_local_admin(request)
        try:
            previous = reasoning_settings.load()
            updated = public_to_settings(payload, previous)
            saved = reasoning_settings.save(updated)
            for provider_id in set(previous.providers) | set(saved.providers):
                if previous.providers.get(provider_id) != saved.providers.get(
                    provider_id
                ):
                    reasoning_budget.invalidate_probes(provider_id)
            notes = record_perception_roles(saved)
            return {
                **settings_to_public(
                    saved, incognito=bool(background.config.incognito)
                ),
                "application_notes": notes,
                "resources": resource_assessment(
                    saved,
                    resident_mode=config.resident_mode,
                    model_overrides={
                        "instruct": config.instruct_model,
                        "thinking": config.thinking_model,
                    },
                ),
            }
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def public_provider_descriptor(descriptor) -> dict[str, Any]:
        provider_id = descriptor.id
        host = descriptor.kind.value == "host_cli"
        network_provider = descriptor.kind.value in {
            "ollama",
            "openai_compatible",
            "openrouter",
            "google",
        }
        return {
            **descriptor.model_dump(mode="json"),
            "label": descriptor.name,
            "installed": bool(descriptor.available) if host else True,
            "reachable": descriptor.available if descriptor.enabled else None,
            "status": (
                "disabled"
                if not descriptor.enabled
                else "ready"
                if descriptor.available
                else "unavailable"
            ),
            "note": descriptor.detail,
            "credential_supported": provider_id
            in {
                "openrouter",
                "openai_compatible",
                "local_audio",
                "google",
                "alibaba",
                "nvidia",
                "opencode",
            },
            "oauth_supported": provider_id == "openrouter",
            "endpoint_configurable": provider_id
            in {
                "ollama",
                "openai_compatible",
                "local_audio",
                "google",
                "alibaba",
                "nvidia",
            },
            "network_provider": network_provider,
        }

    @router.get("/reasoning/providers")
    def reasoning_providers_endpoint() -> dict[str, object]:
        try:
            registry = reasoning_registry()
            return {
                "version": "0.1",
                "providers": [
                    public_provider_descriptor(value)
                    for value in registry.descriptors()
                ],
            }
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.get("/reasoning/models")
    def reasoning_models_endpoint(provider_id: str) -> dict[str, object]:
        try:
            registry = reasoning_registry()
            if provider_id not in registry.ids():
                raise HTTPException(
                    status_code=404, detail=f"unknown reasoning provider: {provider_id}"
                )
            models = [
                value.model_dump(mode="json")
                for value in registry.list_models(provider_id)
            ]
            return {"version": "0.1", "provider_id": provider_id, "models": models}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/reasoning/providers/{provider_id}/probe")
    def reasoning_provider_probe_endpoint(provider_id: str) -> dict[str, object]:
        try:
            registry = reasoning_registry()
            if provider_id not in registry.ids():
                raise HTTPException(
                    status_code=404, detail=f"unknown reasoning provider: {provider_id}"
                )
            return {"provider": public_provider_descriptor(registry.probe(provider_id))}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def credential_name(provider_id: str) -> str:
        return "server_password" if provider_id == "opencode" else "api_key"

    @router.put("/reasoning/providers/{provider_id}/credential")
    def reasoning_provider_credential_endpoint(
        provider_id: str,
        body: ReasoningCredentialRequest,
        request: Request,
    ) -> dict[str, object]:
        require_local_admin(request)
        try:
            settings = reasoning_settings.load()
            provider = settings.providers.get(provider_id)
            if provider_id == "typesafe":
                # The TypeSafe credential lives in the secret store only; the
                # provider stays out of the reasoning registry so Jev remains
                # selectable under decision routing, never language reasoning.
                reasoning_secrets.set(provider_id, body.credential, "api_key")
                if reasoning_budget is not None:
                    reasoning_budget.invalidate_probes(provider_id)
                return {
                    "provider_id": provider_id,
                    "credential_saved": True,
                    "stored_securely": True,
                }
            if provider is None or (
                provider.kind.value not in {"openai_compatible", "openrouter", "google"}
                and provider_id != "opencode"
            ):
                raise HTTPException(
                    status_code=400,
                    detail="this provider does not accept a stored credential",
                )
            name = credential_name(provider_id)
            reasoning_secrets.set(provider_id, body.credential, name)
            providers = dict(settings.providers)
            providers[provider_id] = provider.model_copy(
                update={"credential_ref": name}
            )
            reasoning_settings.save(
                settings.model_copy(update={"providers": providers})
            )
            reasoning_budget.invalidate_probes(provider_id)
            return {
                "provider_id": provider_id,
                "credential_saved": True,
                "stored_securely": True,
            }
        except SecretPersistenceUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except SecretStoreError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/reasoning/providers/{provider_id}/credential")
    def reasoning_provider_credential_delete_endpoint(
        provider_id: str,
        request: Request,
    ) -> dict[str, object]:
        require_local_admin(request)
        try:
            settings = reasoning_settings.load()
            if provider_id == "typesafe":
                deleted = reasoning_secrets.delete(provider_id, "api_key")
                if reasoning_budget is not None:
                    reasoning_budget.invalidate_probes(provider_id)
                return {"provider_id": provider_id, "credential_deleted": deleted}
            provider = settings.providers.get(provider_id)
            if provider is None:
                raise HTTPException(
                    status_code=404, detail=f"unknown reasoning provider: {provider_id}"
                )
            deleted = reasoning_secrets.delete(
                provider_id, credential_name(provider_id)
            )
            providers = dict(settings.providers)
            providers[provider_id] = provider.model_copy(
                update={"credential_ref": None}
            )
            reasoning_settings.save(
                settings.model_copy(update={"providers": providers})
            )
            reasoning_budget.invalidate_probes(provider_id)
            return {"provider_id": provider_id, "credential_deleted": deleted}
        except (SecretStoreError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/reasoning/providers/openrouter/oauth/start")
    @router.post("/reasoning/openrouter/oauth/start")
    def reasoning_openrouter_oauth_start_endpoint(
        request: Request,
    ) -> dict[str, object]:
        require_local_admin(request)
        callback = (
            str(request.base_url).rstrip("/") + "/reasoning/openrouter/oauth/callback"
        )
        try:
            return openrouter_oauth.start(callback)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get(
        "/reasoning/providers/openrouter/oauth/callback",
        response_class=HTMLResponse,
        responses=html_error_response,
    )
    @router.get(
        "/reasoning/openrouter/oauth/callback",
        response_class=HTMLResponse,
        responses=html_error_response,
    )
    def reasoning_openrouter_oauth_callback_endpoint(
        request: Request,
        code: str,
        state: str,
    ) -> Any:
        require_local_admin(request)
        try:
            openrouter_oauth.exchange(code=code, state=state)
        except (
            ValueError,
            SecretStoreError,
            SecretPersistenceUnavailable,
            RuntimeError,
        ) as exc:
            LOGGER.warning("OpenRouter OAuth exchange failed: %s", type(exc).__name__)
            return HTMLResponse(
                status_code=400,
                content=(
                    "<!doctype html><meta charset='utf-8'><title>Oída · OpenRouter</title>"
                    "<h1>OpenRouter connection failed</h1>"
                    "<p>Return to Oída and try the connection again.</p>"
                ),
            )
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><title>Oída · OpenRouter</title>"
            "<h1>OpenRouter connected</h1><p>The credential is stored securely. You can close this window.</p>"
        )

    def retained_account(identifier):
        from oida.reasoning_context import read_record, retained_event
        from oida.reasoning.evidence import covenant_blocks_untyped_prose

        account = retained_event(read_record(identifier))
        if covenant_blocks_untyped_prose(account.get("covenant")):
            raise HTTPException(423, "Retained account is withheld by covenant")
        return account

    @router.get("/reasoning/accounts/{identifier}")
    def retained_account_endpoint(identifier: str):
        return retained_account(identifier)

    @router.get("/listening/audio-decisions")
    def audio_decisions_get_endpoint() -> dict[str, Any]:
        return ctx.audio_health()

    @router.put("/listening/audio-decisions")
    def audio_decisions_update_endpoint(body: dict[str, Any], request: Request) -> dict[str, Any]:
        require_local_admin(request)
        try:
            updated = audio_settings.update(body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if updated.get("enabled") is False:
            from oida.audio_decisions import unload_model

            unload_model()
        return ctx.audio_health()

    @router.get("/reasoning/budget")
    def reasoning_budget_get_endpoint() -> dict[str, Any]:
        return reasoning_budget.state()

    @router.put("/reasoning/budget")
    def reasoning_budget_update_endpoint(
        body: dict[str, Any], request: Request
    ) -> dict[str, Any]:
        require_local_admin(request)
        try:
            # Found while enabling the Gemini trial for G7. update_config returns
            # a BudgetConfig model and this route is typed as returning a dict,
            # so FastAPI rejected the *response* with a 500 after the config had
            # already been applied - the caller was told the request failed
            # while the ledger had in fact been changed. Return the ledger's
            # own state view, which is what GET returns, so the two agree.
            reasoning_budget.update_config(body)
            return reasoning_budget.state()
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/reasoning/providers/{provider_id}/probe-audio")
    def reasoning_provider_probe_audio_endpoint(
        provider_id: str,
        request: Request,
        body: AudioProbeRequest | None = None,
    ) -> dict[str, Any]:
        if request is not None:
            require_local_admin(request)
        model_id = body.model_id if body else None

        def probe():
            result = engine.probe_audio(provider_id, model_id)
            if not result.get("ok"):
                raise HTTPException(status_code=400, detail=result)
            return result

        return operations.run(body.operation_id if body else None, probe)

    @router.get("/conversation")
    def conversation_list_endpoint(
        request: Request, event_id: str | None = None, limit: int = 100
    ) -> dict[str, object]:
        try:
            require_local_admin(request)
            include_local = True
        except HTTPException:
            include_local = False
        values = conversations.list(event_id=event_id, limit=limit, include_local=include_local)
        return {"version": "0.2", "conversations": values, "count": len(values)}

    @router.post("/conversation/ask")
    def conversation_ask_endpoint(req: ConversationAskRequest, request: Request) -> dict[str, object]:
        event = conversation_event(req, request)
        comparisons = comparison_events(req.comparison_event_ids, event.get("id"))
        try:
            return reasoning.ask(
                event=event,
                question=req.question,
                options=conversation_options(req, comparisons),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/conversation/ask/stream", responses=event_stream_response)
    async def conversation_ask_stream_endpoint(req: ConversationAskRequest, request: Request) -> Any:
        event = conversation_event(req, request)
        comparisons = comparison_events(req.comparison_event_ids, event.get("id"))
        options = conversation_options(req, comparisons)

        async def stream():
            yield (
                "event: started\ndata: "
                + json.dumps(
                    {
                        "type": "started",
                        "provider_id": options.provider_id or "configured",
                    }
                )
                + "\n\n"
            )
            try:
                result = await asyncio.to_thread(
                    reasoning.ask,
                    event=event,
                    question=req.question,
                    options=options,
                )
                relisten = (
                    result.get("turn", {}).get("relisten")
                    if isinstance(result.get("turn"), dict)
                    else None
                )
                if relisten:
                    yield (
                        "event: relisten_completed\ndata: "
                        + json.dumps(
                            {"type": "relisten_completed", "relisten": relisten},
                            ensure_ascii=False,
                        )
                        + "\n\n"
                    )
                yield (
                    "event: completed\ndata: "
                    + json.dumps(
                        {"type": "completed", "response": result}, ensure_ascii=False
                    )
                    + "\n\n"
                )
            except Exception:
                LOGGER.exception("reasoning conversation stream failed")
                yield (
                    "event: error\ndata: "
                    + json.dumps(
                        {"type": "error", "detail": "reasoning request failed"},
                        ensure_ascii=False,
                    )
                    + "\n\n"
                )

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.post("/conversation/prepare")
    def conversation_prepare_endpoint(req: ConversationAskRequest, request: Request) -> dict[str, object]:
        event = conversation_event(req, request)
        comparisons = comparison_events(req.comparison_event_ids, event.get("id"))
        try:
            return reasoning.prepare(
                event=event,
                question=req.question,
                options=conversation_options(req, comparisons),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/conversation/commit")
    def conversation_commit_endpoint(
        req: ConversationCommitRequest,
    ) -> dict[str, object]:
        try:
            return reasoning.commit_prepared(
                token=req.prepare_token,
                response=req.response,
            )
        except ResponseValidationError as exc:
            raise HTTPException(
                status_code=422, detail={"message": str(exc), "errors": exc.errors}
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/conversation/{conversation_id}")
    def conversation_get_endpoint(conversation_id: str, request: Request) -> dict[str, object]:
        try:
            value = conversations.get(conversation_id)
            if conversations.contains_local(value):
                require_local_admin(request)
            return {
                "version": "0.2",
                "conversation": value,
            }
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.delete("/conversation/{conversation_id}")
    def conversation_delete_endpoint(conversation_id: str) -> dict[str, object]:
        if not conversations.delete(conversation_id):
            raise HTTPException(
                status_code=404, detail=f"unknown conversation: {conversation_id}"
            )
        return {"version": "0.2", "conversation_id": conversation_id, "deleted": True}


    return router, {
        "reasoning_models_endpoint": reasoning_models_endpoint,
        "reasoning_providers_endpoint": reasoning_providers_endpoint,
        "retained_account": retained_account,
    }
