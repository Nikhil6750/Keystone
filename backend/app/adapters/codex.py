"""Local CLI adapter for the installed `codex` command.

Uses whatever authenticated session the locally installed CLI already has
(subscription-based login) — no API key, no stored credentials, no HTTP
calls. Always invokes `codex exec --json` and sends the prompt through stdin —
never the interactive TUI — from a backend request.

Live-verified against Codex CLI 0.146.0: `exec --json` emits a JSONL event
stream ending in an `item.completed` event whose item is an `agent_message`.
"""

import json
import re
from typing import Any

from app.adapters.base import build_agent_result
from app.adapters.connection import AuthenticationStatus
from app.adapters.error_classification import (
    looks_like_authentication_failure,
    looks_like_permission_failure,
    looks_like_usage_limit_failure,
)
from app.adapters.exceptions import (
    AgentAuthenticationError,
    AgentOutputError,
    AgentPermissionError,
    AgentProcessError,
    AgentUnavailableError,
    AgentUsageLimitError,
)
from app.adapters.local_cli import LocalCLIAdapter
from app.adapters.process_runner import ProcessResult

_AUTH_STATUS_TIMEOUT_SECONDS = 10.0
_AUTH_STATUS_MAX_OUTPUT_CHARACTERS = 2000

# Event `type` values that, per Codex's documented JSON event stream, may
# carry the final user-visible agent message. Checked in order.
_MESSAGE_ITEM_TYPES = ("agent_message", "assistant_message")

# Codex reports a model the signed-in account may not use as
# `model_not_found` / "... model is not supported when using Codex with a
# ChatGPT account". That is a local configuration problem (the `model` in
# ~/.codex/config.toml), not something a retry can fix.
_MODEL_UNAVAILABLE_MARKERS = ("model_not_found", "model is not supported", "does not exist")
_MODEL_NAME = re.compile(r"[Tt]he '([^']{1,80})' model")
_ERROR_MESSAGE_LIMIT = 300


def _error_text(value: Any) -> str:
    """The human-readable message inside a Codex error payload, which may
    be a plain string, a dict, or a JSON-encoded provider error."""
    if isinstance(value, dict):
        inner = value.get("error")
        if isinstance(inner, dict | str):
            text = _error_text(inner)
            if text:
                return text
        message = value.get("message")
        code = value.get("code")
        text = _error_text(message) if message is not None else ""
        if isinstance(code, str) and code and code not in text:
            text = f"{text} ({code})" if text else code
        return text
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("{"):
            try:
                return _error_text(json.loads(stripped))
            except (json.JSONDecodeError, ValueError):
                pass
        return stripped
    return ""


def codex_error_messages(stdout: str) -> list[str]:
    """Messages of the `error` / `turn.failed` events in a Codex JSONL
    stream, in order, de-duplicated."""
    messages: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "error":
            text = _error_text(event.get("message", event))
        elif kind == "turn.failed":
            text = _error_text(event.get("error", event))
        else:
            continue
        if text and text not in messages:
            messages.append(text)
    return messages


class CodexAdapter(LocalCLIAdapter):
    """Executes workflow steps via `codex exec --json`."""

    def _build_result(self, result: ProcessResult) -> dict[str, Any]:
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            raise AgentOutputError("codex produced no JSONL output")

        events: list[dict[str, Any]] = []
        for line in lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue  # ignore a stray non-JSON progress line, never fail on it alone
            if isinstance(event, dict):
                events.append(event)

        if not events:
            raise AgentOutputError("codex produced no parsable JSON events")

        for event in events:
            if event.get("type") == "error":
                message = _error_text(event.get("message")) or "codex reported an error"
                self._classify_and_raise(message)

        message_text = _extract_final_message(events)
        if not message_text:
            combined = " ".join(json.dumps(e, sort_keys=True) for e in events[-3:])
            raise AgentOutputError(
                f"codex produced no final agent message in its event stream: {combined[:200]}"
            )

        thread_id = next(
            (event.get("thread_id") for event in events if event.get("thread_id")), None
        )
        return build_agent_result(
            agent_type=self._profile.agent_type,
            content=message_text,
            execution_mode="local_cli",
            extra_metadata={"provider_session_id": thread_id},
        )

    def _classify_failed_process(self, error: AgentProcessError) -> None:
        """`codex exec --json` reports why a turn failed as `error` /
        `turn.failed` events on stdout; its stderr only says "Reading prompt
        from stdin...". Recover the real reason (classified, bounded)."""
        messages = codex_error_messages(error.stdout)
        if messages:
            self._classify_and_raise(messages[-1])

    @staticmethod
    def _classify_and_raise(text: str) -> None:
        """Best-effort classification of the provider's sanitized error text."""
        lowered = text.lower()
        if any(marker in lowered for marker in _MODEL_UNAVAILABLE_MARKERS) and "model" in lowered:
            match = _MODEL_NAME.search(text)
            model = f"'{match.group(1)}'" if match else "the configured model"
            raise AgentUnavailableError(
                f"Codex is set to use {model}, which your account cannot use. "
                "Set KeyStone's Codex Model setting (KEYSTONE_CODEX_MODEL) to a supported model, "
                "or check the model in ~/.codex/config.toml."
            )
        if looks_like_authentication_failure(text):
            raise AgentAuthenticationError(
                "Codex reported an authentication failure. Run `codex login` locally."
            )
        if looks_like_usage_limit_failure(text):
            raise AgentUsageLimitError("Codex reported a usage or rate limit.")
        if looks_like_permission_failure(text):
            raise AgentPermissionError("Codex requires a sandbox/approval only a human can grant.")
        raise AgentOutputError(f"codex reported an error: {text.strip()[:_ERROR_MESSAGE_LIMIT]}")

    def check_authentication(self) -> AuthenticationStatus:
        """Run `codex login status` and classify its minimal text status."""
        try:
            result = self._process_runner.run(
                self._profile.executable,
                ["login", "status"],
                stdin_text=None,
                timeout_seconds=_AUTH_STATUS_TIMEOUT_SECONDS,
                max_output_characters=_AUTH_STATUS_MAX_OUTPUT_CHARACTERS,
            )
        except Exception:  # noqa: BLE001 - any failure here is just "unknown", never fatal
            return AuthenticationStatus.UNKNOWN

        text = (result.stdout + " " + result.stderr).lower()
        if "logged in" in text and "not logged in" not in text:
            return AuthenticationStatus.AUTHENTICATED
        if "not logged in" in text or looks_like_authentication_failure(text):
            return AuthenticationStatus.UNAUTHENTICATED
        return AuthenticationStatus.UNKNOWN


def _extract_final_message(events: list[dict[str, Any]]) -> str | None:
    for event in reversed(events):
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") in _MESSAGE_ITEM_TYPES:
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                return text.strip()
        if event.get("type") in _MESSAGE_ITEM_TYPES:
            text = event.get("text") or event.get("message")
            if isinstance(text, str) and text.strip():
                return text.strip()
    return None
