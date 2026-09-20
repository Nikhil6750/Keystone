"""A bounded, tool-using coding agent for OpenAI-compatible chat APIs.

```
task prompt -> model -> tool_calls -> KeyStone runs a confined tool
                 ^                          |
                 +------- tool result ------+   (bounded loop)
                 -> final message -> existing KeyStone verification/integration
```

Provider-neutral: `OpenAICompatibleConfig` carries the endpoint, model and the
*name* of the key variable. OpenRouter is the first user
(`app.integrations.openrouter`); another OpenAI-compatible endpoint would only
need its own config. The runtime owns no scheduling, routing or verification --
it is a normal `AgentExecutor`, so health, failover, worktrees, verification,
learning and integration are the existing ones.

Safety: all file/command tools run through `WorkspaceSandbox`, confined to the
step's task worktree (`StepExecutionRequest.workspace_root`); without one the
agent refuses to run. The API key is read from the environment per request,
sent only in the Authorization header and never logged, returned or embedded in
an exception. Provider response bodies are never echoed.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from app.adapters.agent_tools import SandboxLimits, ToolError, WorkspaceSandbox, tool_schemas
from app.adapters.base import build_agent_result
from app.adapters.connection import (
    AuthenticationStatus,
    ConnectionStatus,
    InstallationStatus,
)
from app.adapters.exceptions import (
    AgentAdapterError,
    AgentAuthenticationError,
    AgentConfigurationError,
    AgentOutputError,
    AgentProcessError,
    AgentTimeoutError,
    AgentUnavailableError,
    AgentUsageLimitError,
)
from app.adapters.prompt_builder import PromptBuilder
from app.engine.executor import StepExecutionRequest

logger = logging.getLogger(__name__)

NO_TOOL_SUPPORT = "Model is connected but does not support KeyStone execution tools."
INVALID_TOOL_CALL = (
    "Model returned a tool call, but it was not a valid one (wrong tool or arguments)."
)
_MAX_RESPONSE_BYTES = 2_000_000
_MAX_MALFORMED_TOOL_CALLS = 2
_MAX_TOOL_LOG = 60

_SYSTEM_PROMPT = (
    "You are a coding agent executing ONE task inside an isolated Git worktree. "
    "Use the provided tools to do the work: list_files/read_file/search_files to "
    "inspect, write_file to create or change files, run_command/run_tests to run "
    "the code and its tests, git_diff to review your changes. All paths are relative "
    "to the workspace root; you cannot access anything outside it. Do not paste code "
    "into your reply -- write it to files with write_file. When the task is complete "
    "and the tests you added pass, reply with a short plain-text summary and no tool call."
)

ActivityListener = Callable[[str, str, str], None]
_activity_listener: ActivityListener | None = None


def set_activity_listener(listener: ActivityListener | None) -> None:
    """`listener(task_key, tool_name, summary)` is called from the worker
    thread for every tool KeyStone actually executes (observable activity
    only -- never model reasoning)."""
    global _activity_listener  # noqa: PLW0603
    _activity_listener = listener


def _notify(task_key: str, tool: str, summary: str) -> None:
    listener = _activity_listener
    if listener is not None:
        try:
            listener(task_key, tool, summary)
        except Exception:  # noqa: BLE001 - display only
            logger.debug("activity_listener_failed")


@dataclass(frozen=True)
class OpenAICompatibleConfig:
    agent_type: str
    provider_label: str  # e.g. "OpenRouter" -- used in user-facing messages
    base_url: str
    model: str
    api_key_env_var: str
    max_iterations: int = 25
    request_timeout_seconds: float = 120.0
    total_timeout_seconds: float = 900.0
    max_tokens: int = 4096
    max_prompt_characters: int = 20_000
    user_agent: str = "Keystone-Agent"

    @property
    def chat_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/chat/completions"

    def api_key(self) -> str | None:
        value = os.environ.get(self.api_key_env_var, "").strip()
        return value or None


@dataclass(frozen=True)
class ChatHttpResponse:
    status_code: int
    body: bytes


class ChatTransport(Protocol):
    def post(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> ChatHttpResponse: ...


class HttpxChatTransport:
    """Synchronous httpx transport (agents run in worker threads)."""

    def __init__(self, *, httpx_transport: Any = None) -> None:
        self._httpx_transport = httpx_transport

    def post(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> ChatHttpResponse:
        import httpx

        try:
            with httpx.Client(timeout=timeout, transport=self._httpx_transport) as client:
                response = client.post(url, headers=headers, json=body)
        except httpx.TimeoutException:
            raise AgentTimeoutError("the model API request timed out") from None
        except httpx.HTTPError as exc:
            raise AgentProcessError(
                f"could not reach the model API ({type(exc).__name__})"
            ) from None
        if len(response.content) > _MAX_RESPONSE_BYTES:
            raise AgentOutputError("model API response was too large")
        return ChatHttpResponse(response.status_code, response.content)


def classify_http_error(status: int, body: bytes, provider: str) -> AgentAdapterError:
    """Fixed, safe messages only. The provider body is inspected (never
    displayed) solely to recognise a "model has no tool support" rejection."""
    text = body[:4000].decode("utf-8", errors="ignore").lower()
    if status in (401, 403):
        return AgentAuthenticationError(f"{provider} rejected the API key (HTTP {status})")
    if status == 402:
        return AgentUsageLimitError(f"{provider} reports insufficient credits (HTTP 402)")
    if status == 429:
        return AgentUsageLimitError(f"{provider} rate limit reached (HTTP 429)")
    if status in (400, 404) and ("tool" in text or "function" in text):
        return AgentUnavailableError(NO_TOOL_SUPPORT)
    if status == 404:
        return AgentUnavailableError(f"{provider} model or endpoint not found (HTTP 404)")
    if status == 400:
        return AgentConfigurationError(f"{provider} rejected the request (HTTP 400)")
    if status == 408:
        return AgentTimeoutError(f"{provider} request timed out (HTTP 408)")
    return AgentProcessError(f"{provider} returned an error (HTTP {status})")


@dataclass
class _Completion:
    message: dict[str, Any]
    model: str | None


class OpenAICompatibleAgentAdapter:
    """`AgentExecutor` + `ConnectionVerifier` for a tool-calling API model."""

    def __init__(
        self,
        config: OpenAICompatibleConfig,
        *,
        transport: ChatTransport | None = None,
        sandbox_limits: SandboxLimits | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._transport = transport or HttpxChatTransport()
        self._limits = sandbox_limits or SandboxLimits()
        self._clock = clock
        self._prompts = PromptBuilder(max_prompt_characters=config.max_prompt_characters)

    # -- HTTP ---------------------------------------------------------------------------

    def _complete(
        self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]]
    ) -> _Completion:
        key = self._config.api_key()
        if key is None:
            raise AgentAuthenticationError(
                f"{self._config.provider_label} API key is not set ({self._config.api_key_env_var})"
            )
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self._config.user_agent,
            "Authorization": f"Bearer {key}",
        }
        body: dict[str, Any] = {
            "model": self._config.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "max_tokens": self._config.max_tokens,
            "temperature": 0,
        }
        response = self._transport.post(
            self._config.chat_url, headers, body, self._config.request_timeout_seconds
        )
        if not 200 <= response.status_code < 300:
            raise classify_http_error(
                response.status_code, response.body, self._config.provider_label
            )
        try:
            payload = json.loads(response.body.decode("utf-8"))
            message = payload["choices"][0]["message"]
        except (UnicodeDecodeError, ValueError, KeyError, IndexError, TypeError):
            raise AgentOutputError(
                f"{self._config.provider_label} returned a response that was not a chat completion"
            ) from None
        if not isinstance(message, dict):
            raise AgentOutputError("model API message was not an object")
        model = payload.get("model") if isinstance(payload, dict) else None
        return _Completion(message, model if isinstance(model, str) and model else None)

    # -- execution -------------------------------------------------------------------------

    def execute(self, request: StepExecutionRequest) -> dict[str, Any]:
        if not request.workspace_root:
            raise AgentConfigurationError(
                "an API-model agent needs an assigned task workspace; none was provided"
            )
        try:
            sandbox = WorkspaceSandbox(request.workspace_root, self._limits)
        except ToolError as exc:
            raise AgentConfigurationError(str(exc)) from None
        task_key = str((request.step_input or {}).get("task_key", request.step_name))
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": self._prompts.build(request)},
        ]
        tools = tool_schemas()
        deadline = self._clock() + self._config.total_timeout_seconds
        tool_log: list[str] = []
        tool_calls_made = 0
        malformed = 0
        reported_model: str | None = None

        for iteration in range(1, self._config.max_iterations + 1):
            if self._clock() > deadline:
                raise AgentTimeoutError("the agent exceeded its total time budget")
            completion = self._complete(messages, tools=tools)
            reported_model = completion.model or reported_model
            message = completion.message
            calls = message.get("tool_calls") or []
            assistant: dict[str, Any] = {"role": "assistant", "content": message.get("content")}
            if calls:
                assistant["tool_calls"] = calls
            messages.append(assistant)

            if not calls:
                content = message.get("content")
                text = content.strip() if isinstance(content, str) else ""
                if not text and tool_calls_made == 0:
                    raise AgentOutputError("the model returned neither a tool call nor a message")
                return build_agent_result(
                    agent_type=self._config.agent_type,
                    content=text or f"Completed after {tool_calls_made} tool call(s).",
                    execution_mode="api_tools",
                    extra_metadata={
                        "provider": self._config.provider_label,
                        "models_reported": [reported_model] if reported_model else [],
                        "iterations": iteration,
                        "tool_calls": tool_calls_made,
                        "tools": tool_log[:_MAX_TOOL_LOG],
                    },
                )

            for call in calls:
                name, arguments, problem = self._parse_call(call)
                call_id = call.get("id") if isinstance(call, dict) else None
                call_id = call_id if isinstance(call_id, str) and call_id else uuid.uuid4().hex
                if problem is not None:
                    malformed += 1
                    if malformed >= _MAX_MALFORMED_TOOL_CALLS:
                        raise AgentOutputError("the model produced repeated malformed tool calls")
                    result = f"error: {problem}"
                else:
                    summary = self._summary(name, arguments)
                    _notify(task_key, name, summary)
                    tool_calls_made += 1
                    if len(tool_log) < _MAX_TOOL_LOG:
                        tool_log.append(summary)
                    try:
                        result = sandbox.execute(name, arguments)
                    except ToolError as exc:
                        result = f"error: {exc}"
                messages.append({"role": "tool", "tool_call_id": call_id, "content": result})

        raise AgentOutputError(
            f"the agent did not finish within {self._config.max_iterations} tool iterations"
        )

    @staticmethod
    def _parse_call(call: object) -> tuple[str, dict[str, Any], str | None]:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            return "", {}, "malformed tool call"
        function = call["function"]
        name = function.get("name")
        raw = function.get("arguments", "{}")
        if not isinstance(name, str) or not name:
            return "", {}, "tool call has no name"
        try:
            arguments = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
        except ValueError:
            return name, {}, "tool arguments were not valid JSON"
        if not isinstance(arguments, dict):
            return name, {}, "tool arguments must be a JSON object"
        return name, arguments, None

    @staticmethod
    def _summary(name: str, arguments: dict[str, Any]) -> str:
        target = arguments.get("path") or arguments.get("command") or arguments.get("pattern") or ""
        return f"{name} {str(target)[:80]}".strip()

    # -- ConnectionVerifier ----------------------------------------------------------------------

    def detect(self) -> InstallationStatus:
        configured = bool(self._config.model) and self._config.api_key() is not None
        return InstallationStatus.INSTALLED if configured else InstallationStatus.NOT_INSTALLED

    def read_version(self) -> str | None:
        return None

    def check_authentication(self) -> AuthenticationStatus:
        return AuthenticationStatus.UNKNOWN

    def verify_connection(self) -> tuple[ConnectionStatus, str]:
        """One tiny request that requires a *valid tool call* -- so "connected"
        also proves the model supports KeyStone's execution tools."""
        token = f"KEYSTONE_{self._config.agent_type.upper()}_{uuid.uuid4().hex[:10]}"
        ping = {
            "type": "function",
            "function": {
                "name": "keystone_ping",
                "description": "Confirm tool calling works.",
                "parameters": {
                    "type": "object",
                    "properties": {"token": {"type": "string"}},
                    "required": ["token"],
                },
            },
        }
        messages = [
            {
                "role": "user",
                "content": f"Call the keystone_ping tool with token={token}. Do not reply in text.",
            }
        ]
        try:
            completion = self._complete(messages, tools=[ping])
        except AgentAdapterError as exc:
            return ConnectionStatus.VERIFICATION_FAILED, str(exc)
        # `content` may be null/empty here: a valid tool call is the answer.
        calls = completion.message.get("tool_calls") or []
        for call in calls:
            name, arguments, problem = self._parse_call(call)
            if problem is None and name == "keystone_ping" and arguments.get("token") == token:
                return (
                    ConnectionStatus.CONNECTED,
                    "Verified: API reachable and the model made a valid tool call",
                )
        if calls:
            return ConnectionStatus.VERIFICATION_FAILED, INVALID_TOOL_CALL
        return ConnectionStatus.VERIFICATION_FAILED, NO_TOOL_SUPPORT


__all__ = [
    "NO_TOOL_SUPPORT",
    "ChatHttpResponse",
    "ChatTransport",
    "HttpxChatTransport",
    "OpenAICompatibleAgentAdapter",
    "OpenAICompatibleConfig",
    "classify_http_error",
    "set_activity_listener",
]
