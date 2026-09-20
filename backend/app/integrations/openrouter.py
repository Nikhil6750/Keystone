"""OpenRouter support: manager/planner AND a real execution agent.

Two independent roles share one configuration (`OPENROUTER_API_KEY`,
`OPENROUTER_MODEL`):

- planner: `build_openrouter_manager()` -- a `ManagerModel` (opt-in with
  `--manager openrouter`);
- execution agent: `build_openrouter_agent()` -- KeyStone's own bounded,
  worktree-confined tool loop (`app.adapters.openai_agent`) drives the model,
  so it edits files and runs tests like a CLI agent. Whether a *given model*
  supports tool calling is proven by the connection check, never assumed.

Built on the existing OpenAI-compatible Chat-Completions adapter
(`app.integrations.nemotron`, which is generic over base URL / model / key
variable), so other OpenAI-compatible endpoints can reuse the same seam later
without a new framework.

Secrets: only the *name* of the key variable is ever stored in config; the key
is read from the environment at request time, sent only in the Authorization
header, and never logged, printed or placed in an event.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass

from app.adapters.openai_agent import OpenAICompatibleAgentAdapter, OpenAICompatibleConfig
from app.integrations.nemotron.adapter import NemotronManagerModel
from app.integrations.nemotron.config import NemotronConfig
from app.integrations.nemotron.errors import NemotronResponseError, NemotronTransportError
from app.integrations.nemotron.transport import (
    HttpxNemotronTransport,
    NemotronTransport,
    TransportRequest,
)

KEY_ENV_VAR = "OPENROUTER_API_KEY"
MODEL_ENV_VAR = "OPENROUTER_MODEL"
BASE_URL_ENV_VAR = "OPENROUTER_BASE_URL"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"

EXECUTION_ROLE = "Manager/Planner + Execution agent"
EXECUTES_TASKS = True

_TEST_MAX_TOKENS = 8
_TEST_TIMEOUT_SECONDS = 30.0


def configured_model() -> str | None:
    value = os.environ.get(MODEL_ENV_VAR, "").strip()
    return value or None


def key_configured() -> bool:
    return bool(os.environ.get(KEY_ENV_VAR, "").strip())


def build_config(model: str) -> NemotronConfig:
    return NemotronConfig(
        base_url=os.environ.get(BASE_URL_ENV_VAR, "").strip() or DEFAULT_BASE_URL,
        model=model,
        api_key_env_var=KEY_ENV_VAR,
        user_agent_product="Keystone-OpenRouter-Adapter",
        provider_label="openrouter",
        send_reasoning_effort=False,
        max_output_tokens=2048,
        timeout_seconds=60.0,
    )


def build_openrouter_manager(
    transport: NemotronTransport | None = None,
) -> tuple[NemotronManagerModel | None, str | None]:
    """`(manager, None)` when configured, else `(None, actionable problem)`."""
    if not key_configured():
        return None, f"OpenRouter is not configured: set {KEY_ENV_VAR}"
    model = configured_model()
    if model is None:
        return None, f"OpenRouter has no model: set {MODEL_ENV_VAR} (KeyStone never guesses one)"
    return NemotronManagerModel(config=build_config(model), transport=transport), None


def build_openrouter_agent(
    transport: object | None = None, *, max_prompt_characters: int = 20_000
) -> tuple[OpenAICompatibleAgentAdapter | None, str | None]:
    """A real, tool-using execution agent on the same endpoint/model/key as the
    planner: `(agent, None)` when configured, else `(None, actionable problem)`."""
    if not key_configured():
        return None, f"OpenRouter is not configured: set {KEY_ENV_VAR}"
    model = configured_model()
    if model is None:
        return None, f"OpenRouter has no model: set {MODEL_ENV_VAR} (KeyStone never guesses one)"
    config = OpenAICompatibleConfig(
        agent_type="openrouter",
        provider_label="OpenRouter",
        base_url=os.environ.get(BASE_URL_ENV_VAR, "").strip() or DEFAULT_BASE_URL,
        model=model,
        api_key_env_var=KEY_ENV_VAR,
        max_prompt_characters=max_prompt_characters,
        user_agent="Keystone-OpenRouter-Agent",
    )
    return OpenAICompatibleAgentAdapter(config, transport=transport), None  # type: ignore[arg-type]


@dataclass(frozen=True)
class OpenRouterStatus:
    configured: bool
    model: str | None
    connected: bool | None  # None = not tested
    detail: str
    reported_model: str | None = None
    role: str = EXECUTION_ROLE
    executes_tasks: bool = EXECUTES_TASKS


_STATUS_TEXT = {
    401: "authentication failed (check the API key)",
    403: "authentication failed (key not permitted)",
    402: "insufficient credits",
    404: "model or endpoint not found (check the model id)",
    408: "request timed out",
    429: "rate limited",
}


async def check_connection(
    transport: NemotronTransport | None = None, *, test: bool = True
) -> OpenRouterStatus:
    """Configuration status plus (optionally) ONE minimal real request
    (`max_tokens=8`). Every failure is reduced to a safe fixed message --
    never the key, headers, or provider body."""
    model = configured_model()
    has_key = key_configured()
    if not has_key or model is None:
        missing = [n for n, ok in ((KEY_ENV_VAR, has_key), (MODEL_ENV_VAR, model)) if not ok]
        return OpenRouterStatus(False, model, None, f"not configured: set {', '.join(missing)}")
    if not test:
        return OpenRouterStatus(True, model, None, "configured (connection not tested)")

    config = build_config(model)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    api_key = config.resolve_api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = TransportRequest(
        url=config.chat_completions_url,
        headers=headers,
        json_body={
            "model": model,
            "messages": [{"role": "user", "content": "Reply with the single word OK."}],
            "max_tokens": _TEST_MAX_TOKENS,
            "temperature": 0,
        },
        timeout_seconds=_TEST_TIMEOUT_SECONDS,
        max_response_body_bytes=config.max_response_body_bytes,
    )
    try:
        client = transport or HttpxNemotronTransport()
        response = await client.post(request)
    except NemotronTransportError as exc:
        return OpenRouterStatus(
            True, model, False, "request timed out" if exc.is_timeout else "endpoint unreachable"
        )
    except NemotronResponseError:
        return OpenRouterStatus(True, model, False, "response too large")
    except Exception as exc:  # noqa: BLE001 - never leak details
        return OpenRouterStatus(True, model, False, f"unexpected error ({type(exc).__name__})")

    if not 200 <= response.status_code < 300:
        text = _STATUS_TEXT.get(response.status_code, f"unexpected status {response.status_code}")
        return OpenRouterStatus(True, model, False, text)
    try:
        payload = json.loads(response.body.decode("utf-8"))
        message = payload["choices"][0]["message"]
        reported = payload.get("model")
    except (UnicodeDecodeError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return OpenRouterStatus(True, model, False, "response was not a chat completion")
    if not isinstance(message, dict):
        return OpenRouterStatus(True, model, False, "response was not a chat completion")
    # A 2xx, well-formed completion proves endpoint, key and model id. It does
    # NOT need visible text: a tool-capable or reasoning model may legitimately
    # answer this tiny probe with `content: null` (tool_calls / spent its token
    # budget reasoning). Tool capability is proven separately, strictly, by the
    # execution-readiness probe -- never inferred from this one.
    return OpenRouterStatus(
        True,
        model,
        True,
        "connected",
        reported_model=reported if isinstance(reported, str) and reported else None,
    )


__all__ = [
    "EXECUTES_TASKS",
    "EXECUTION_ROLE",
    "OpenRouterStatus",
    "build_config",
    "build_openrouter_manager",
    "check_connection",
    "configured_model",
    "key_configured",
]
