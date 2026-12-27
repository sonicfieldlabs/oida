"""Codex app-server adapter using the user's existing host authentication."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from oida.agent_listening import codex as app_server
from oida.agent_listening.contracts import Refusal, decode
from oida.agent_listening.protocol import Deadline, Wire
from oida.reasoning.contracts import (
    strict_output_schema,
    ModelDescriptor,
    ProviderDescriptor,
    ProviderRequest,
    ProviderResult,
)

from .base import (
    CommandRunner,
    ProviderTransportError,
    error_result,
    executable_path,
    host_environment,
    normalized_result,
    require_matching_provider,
    run_command,
)


CodexTurnExecutor = Callable[..., Mapping[str, Any]]
CodexModelLister = Callable[..., list[Mapping[str, Any]]]

_DISABLED_CODEX_FEATURES = (
    "apps",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "goals",
    "hooks",
    "image_generation",
    "in_app_browser",
    "multi_agent",
    "plugins",
    "plugin_sharing",
    "shell_snapshot",
    "shell_tool",
    "skill_mcp_dependency_install",
    "tool_call_mcp_elicitation",
    "tool_suggest",
    "unified_exec",
    "workspace_dependencies",
)


@contextmanager
def _app_server(argv: Sequence[str], cwd: str, env: Mapping[str, str], timeout: float):
    """Keep host authentication for text only. Never launch the audio service."""
    deadline = Deadline(time.monotonic() + timeout, lambda: False)
    try:
        with subprocess.Popen(
            list(argv),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=cwd,
            env=dict(env),
            shell=False,
            close_fds=True,
        ) as process:
            try:
                wire = Wire(process, deadline, audio=False)
                app_server.initialize(wire)
                yield wire
            finally:
                process.kill()
                process.wait(timeout=2)
    except (OSError, subprocess.SubprocessError):
        raise ProviderTransportError("Codex app-server transport unavailable") from None


def _execute_codex_turn(
    *,
    argv: Sequence[str],
    thread_params: Mapping[str, Any],
    turn_params: Mapping[str, Any],
    timeout: float,
    cwd: str,
    env: Mapping[str, str],
) -> Mapping[str, Any]:
    receipt: dict[str, Any] = {}
    with _app_server(argv, cwd, env, timeout) as wire:
        text, duration = app_server.execute(wire, thread_params, turn_params, receipt)
    result = {"content": text, "duration_ms": duration, "model_id": receipt["effective_model"]}
    if usage := receipt.get("usage"):
        result["usage"] = {
            "input_tokens": usage["inputTokens"],
            "output_tokens": usage["outputTokens"],
            "total_tokens": usage["totalTokens"],
        }
    return result


def _list_codex_models(
    *,
    argv: Sequence[str],
    timeout: float,
    cwd: str,
    env: Mapping[str, str],
) -> list[Mapping[str, Any]]:
    with _app_server(argv, cwd, env, timeout) as wire:
        return [
            row
            for row in app_server.model_pages(wire)
            if row.get("hidden") is False
            and isinstance(row.get("inputModalities"), list)
            and "text" in row["inputModalities"]
        ]


def _effort(request: ProviderRequest) -> str:
    effort = request.metadata.get("reasoning_effort", "medium")
    if effort not in ("none", "minimal", "low", "medium", "high", "xhigh", "ultra"):
        raise ValueError("Unsupported Codex reasoning effort")
    return effort


class CodexProvider:
    provider_id = "codex"

    def __init__(
        self,
        *,
        executable: str = "codex",
        runner: CommandRunner = run_command,
        turn_executor: CodexTurnExecutor = _execute_codex_turn,
        model_lister: CodexModelLister = _list_codex_models,
    ) -> None:
        self.executable = executable
        self._runner = runner
        self._turn_executor = turn_executor
        self._model_lister = model_lister

    def _argv(self, path: str, effort: str = "high") -> list[str]:
        disabled = [part for feature in _DISABLED_CODEX_FEATURES for part in ("--disable", feature)]
        return [
            path,
            *disabled,
            "-c",
            f"model_reasoning_effort={json.dumps(effort)}",
            "-c",
            'web_search="disabled"',
            "-c",
            "mcp_servers={}",
            "-c",
            'shell_environment_policy.inherit="none"',
            "app-server",
            "--stdio",
        ]

    def probe(self) -> ProviderDescriptor:
        path = executable_path(self.executable)
        authenticated = False
        detail = "Codex CLI is not installed"
        if path:
            result = self._runner(
                [path, "-c", 'model_reasoning_effort="high"', "login", "status"],
                timeout=10,
                env=host_environment("CODEX_", "OPENAI_"),
            )
            # Current Codex releases write the human-readable login status to
            # stderr, while older releases used stdout.
            status_text = f"{result.stdout}\n{result.stderr}".lower()
            authenticated = result.returncode == 0 and "logged in" in status_text
            detail = (
                "Codex host authentication is available"
                if authenticated
                else "Codex CLI is installed but not authenticated"
            )
        return ProviderDescriptor(
            id=self.provider_id,
            name="Codex",
            kind="host_cli",
            locality="unknown",
            enabled=True,
            available=path is not None,
            authenticated=authenticated,
            capabilities=["host_subscription", "structured_output", "ephemeral", "read_only"],
            detail=detail,
        )

    def list_models(self) -> list[ModelDescriptor]:
        path = executable_path(self.executable)
        if not path:
            return []
        try:
            with tempfile.TemporaryDirectory(prefix="oida-codex-models-") as cwd:
                rows = self._model_lister(
                    argv=self._argv(path),
                    timeout=15,
                    cwd=cwd,
                    env=host_environment("CODEX_", "OPENAI_"),
                )
        except (ProviderTransportError, ValueError, Refusal):
            return []
        output: list[ModelDescriptor] = []
        for row in rows:
            model_id = str(row.get("model") or row.get("id") or "")
            if not model_id:
                continue
            efforts = row.get("supportedReasoningEfforts")
            output.append(
                ModelDescriptor(
                    id=model_id,
                    provider_id=self.provider_id,
                    name=str(row.get("displayName") or model_id),
                    capabilities=["text", "structured_output", "reasoning"],
                    locality="unknown",
                    metadata={
                        "default": bool(row.get("isDefault")),
                        "reasoning_efforts": efforts if isinstance(efforts, list) else [],
                    },
                )
            )
        return output

    @staticmethod
    def thread_params(request: ProviderRequest, cwd: str) -> dict[str, Any]:
        params: dict[str, Any] = {
            "cwd": cwd,
            "developerInstructions": request.system_prompt,
            **app_server.thread_options(),
            "personality": "none",
            "config": {
                "model_reasoning_effort": _effort(request),
                "web_search": "disabled",
                "mcp_servers": {},
                "shell_environment_policy": {"inherit": "none"},
            },
        }
        if request.model_id:
            params["model"] = request.model_id
        return params

    @staticmethod
    def turn_params(request: ProviderRequest) -> dict[str, Any]:
        return {
            "input": [{"type": "text", "text": request.user_prompt}],
            "outputSchema": strict_output_schema(request.response_schema),
            "effort": _effort(request),
            "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
            "approvalPolicy": "never",
            "personality": "none",
        }

    def complete(self, request: ProviderRequest) -> ProviderResult:
        require_matching_provider(request, self.provider_id)
        path = executable_path(self.executable)
        if not path:
            return error_result(request, "Codex CLI is not installed")
        started = time.monotonic()
        try:
            with tempfile.TemporaryDirectory(prefix="oida-codex-") as cwd:
                result = self._turn_executor(
                    argv=self._argv(path, _effort(request)),
                    thread_params=self.thread_params(request, cwd),
                    turn_params=self.turn_params(request),
                    timeout=request.timeout_seconds,
                    cwd=cwd,
                    env=host_environment("CODEX_", "OPENAI_"),
                )
            content = result.get("content")
            if not isinstance(content, str):
                raise ProviderTransportError("Codex returned no content")
            actual_model = result.get("model_id")
            if request.model_id and actual_model is not None and actual_model != request.model_id:
                raise ProviderTransportError("Codex returned another model")
            duration = result.get("duration_ms")
            try:
                parsed = decode(content)
            except Refusal:
                raise ProviderTransportError("Invalid structured Codex response") from None
            normalized = normalized_result(
                request,
                content=content,
                parsed=parsed,
                usage=result.get("usage"),
                latency_ms=(
                    float(duration)
                    if isinstance(duration, (float, int))
                    else (time.monotonic() - started) * 1000
                ),
                metadata={"isolation": "ephemeral_no_tools_read_only_no_network"},
            )
            if normalized.status != "ok":
                return error_result(
                    request,
                    "Invalid structured Codex response",
                    metadata={"structured_output_invalid": True},
                )
            return (
                normalized.model_copy(update={"model_id": actual_model})
                if isinstance(actual_model, str) and actual_model
                else normalized
            )
        except (ProviderTransportError, ValueError, Refusal) as exc:
            return error_result(request, exc, latency_ms=(time.monotonic() - started) * 1000)
