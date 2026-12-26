"""Provider adapters for the canonical coding-agent model contract."""

from __future__ import annotations

import json
import logging
import re
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI

from looplane.cache_strategy import (
    ProviderCacheTrace,
    apply_provider_cache_defaults,
    provider_cache_trace,
)
from looplane.contracts import (
    ConversationItem,
    InjectedContext,
    Message,
    ModelCapabilities,
    ModelProtocol,
    ModelTurn,
    ToolCall,
    ToolDefinition,
    ToolObservation,
    Usage,
)
from looplane.dialect import Dialect, encode_inband_history


class ProviderErrorKind(StrEnum):
    """Stable failure categories understood by retry/orchestration policy."""

    RETRYABLE = "retryable"
    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    QUOTA_EXHAUSTED = "quota_exhausted"
    INVALID_REQUEST = "invalid_request"
    PROVIDER = "provider"


class ProviderError(RuntimeError):
    """A provider failure normalized without exposing an SDK exception."""

    def __init__(
        self,
        message: str,
        *,
        kind: ProviderErrorKind,
        provider_name: str,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
        provider_code: str | int | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.provider_name = provider_name
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.provider_code = provider_code
        self.request_id = request_id

    @property
    def retryable(self) -> bool:
        return self.kind in {ProviderErrorKind.RETRYABLE, ProviderErrorKind.RATE_LIMIT}

    @property
    def fallbackable(self) -> bool:
        """Whether this error should trigger a fallback to the next candidate."""
        return self.kind in {
            ProviderErrorKind.RETRYABLE,
            ProviderErrorKind.RATE_LIMIT,
            ProviderErrorKind.QUOTA_EXHAUSTED,
        }


@runtime_checkable
class ModelProvider(Protocol):
    """Canonical, non-streaming provider boundary consumed by the agent loop."""

    provider_name: str
    model_id: str
    protocol: ModelProtocol
    capabilities: ModelCapabilities

    async def complete(
        self,
        messages: Sequence[ConversationItem],
        tools: Sequence[ToolDefinition] = (),
    ) -> ModelTurn: ...

    async def aclose(self) -> None: ...


def _capabilities(
    capabilities: ModelCapabilities | None,
    supports_tool_calling: bool | None,
) -> ModelCapabilities:
    if capabilities is not None and supports_tool_calling is not None:
        raise ValueError("pass capabilities or supports_tool_calling, not both")
    if capabilities is not None:
        return capabilities
    return ModelCapabilities(
        tool_calling=bool(supports_tool_calling),
        streaming=False,
        structured_output=False,
    )


def _validated_native_base_url(
    base_url: str,
    *,
    official_base_url: str,
    allow_custom_endpoint: bool,
) -> str:
    normalized = base_url.rstrip("/")
    parsed = urlsplit(normalized)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("provider base_url must be an absolute HTTPS URL")
    if normalized != official_base_url.rstrip("/") and not allow_custom_endpoint:
        raise ValueError(
            "custom provider endpoint requires allow_custom_endpoint=True; "
            "credentials would otherwise be sent to an untrusted host"
        )
    return normalized


def _validated_openai_base_url(base_url: str | None) -> str | None:
    if base_url is None:
        return None
    normalized = base_url.rstrip("/")
    parsed = urlsplit(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise ValueError("base_url must be an absolute HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("base_url must not contain credentials")
    if "?" in normalized or "#" in normalized:
        raise ValueError("base_url must not contain a query or fragment")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("base_url contains an invalid port") from exc
    if parsed.scheme == "http" and not _is_loopback_base_url(normalized):
        raise ValueError("HTTP base_url is only allowed for a loopback host")
    return normalized


def _is_loopback_base_url(base_url: str) -> bool:
    hostname = urlsplit(base_url).hostname
    return hostname is not None and hostname.lower() in {"localhost", "127.0.0.1", "::1"}


def _error_kind(status_code: int | None) -> ProviderErrorKind:
    if status_code in {401, 403}:
        return ProviderErrorKind.AUTH
    if status_code == 429:
        return ProviderErrorKind.RATE_LIMIT
    # 408/409 follow the OpenAI/Anthropic SDK retry convention; 529 is the
    # Cloudflare "overloaded" status used by several upstream providers.
    if status_code in {400, 404, 405, 415, 422}:
        return ProviderErrorKind.INVALID_REQUEST
    if status_code is not None and (status_code >= 500 or status_code in {408, 409}):
        return ProviderErrorKind.RETRYABLE
    return ProviderErrorKind.PROVIDER


# Known provider-specific failure messages get an actionable hint appended, so
# the UI shows what to do instead of a bare HTTP status.
_PROVIDER_ERROR_HINTS: tuple[tuple[str, str], ...] = (
    (
        "guardrail restrictions",
        "Hint: your OpenRouter privacy settings exclude every endpoint serving this "
        "model. Adjust https://openrouter.ai/settings/privacy or pick a different "
        "model with /model.",
    ),
)


def _apply_error_hint(message: str) -> str:
    lowered = message.casefold()
    for pattern, hint in _PROVIDER_ERROR_HINTS:
        if pattern in lowered:
            return f"{message}\n{hint}"
    return message


def _retry_after(headers: Mapping[str, str]) -> float | None:
    """Server-provided retry hint in seconds; ``retry-after-ms`` wins when present."""

    value = headers.get("retry-after-ms")
    if value is not None:
        try:
            return float(value) / 1000.0
        except ValueError:
            pass
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _should_retry_header(headers: Mapping[str, str]) -> bool | None:
    """Honor the ``x-should-retry`` directive used by OpenAI-compatible gateways."""

    value = headers.get("x-should-retry")
    if value == "true":
        return True
    if value == "false":
        return False
    return None


def _is_quota_exhausted(response: httpx.Response, detail: Any) -> bool:
    """Detect hard quota exhaustion (daily cap, shared capacity) vs transient bursts."""
    if response.status_code != 429:
        return False
    if response.headers.get("x-ratelimit-remaining") == "0":
        reset_ms = response.headers.get("x-ratelimit-reset")
        if reset_ms is not None:
            import time as _time

            try:
                reset_in = int(reset_ms) / 1000 - _time.time()
                if reset_in > 600:
                    return True
            except (ValueError, OverflowError):
                pass
    if isinstance(detail, dict):
        error = detail.get("error", detail)
        if isinstance(error, dict):
            source = error.get("limit_source", "")
            if "shared_capacity" in source or "daily" in str(error.get("message", "")).lower():
                return True
    return False


def _http_error(provider_name: str, response: httpx.Response) -> ProviderError:
    try:
        detail = response.json()
    except ValueError:
        detail = response.text
    kind = _error_kind(response.status_code)
    if kind == ProviderErrorKind.RATE_LIMIT and _is_quota_exhausted(response, detail):
        kind = ProviderErrorKind.QUOTA_EXHAUSTED
    should_retry = _should_retry_header(response.headers)
    no_override = {ProviderErrorKind.AUTH, ProviderErrorKind.QUOTA_EXHAUSTED}
    if should_retry is False and kind not in no_override:
        kind = ProviderErrorKind.PROVIDER
    elif should_retry is True and kind in {
        ProviderErrorKind.PROVIDER,
        ProviderErrorKind.INVALID_REQUEST,
    }:
        kind = ProviderErrorKind.RETRYABLE
    return ProviderError(
        f"{provider_name} request failed ({response.status_code}): {detail}",
        kind=kind,
        provider_name=provider_name,
        status_code=response.status_code,
        retry_after_seconds=_retry_after(response.headers),
        request_id=(
            response.headers.get("x-request-id")
            or response.headers.get("request-id")
            or response.headers.get("cf-ray")
        ),
    )


async def _post_json(
    client: httpx.AsyncClient,
    *,
    provider_name: str,
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    try:
        response = await client.post(url, headers=headers, json=payload)
    except (httpx.TimeoutException, httpx.NetworkError) as exc:
        raise ProviderError(
            f"{provider_name} transport failed: {exc}",
            kind=ProviderErrorKind.RETRYABLE,
            provider_name=provider_name,
        ) from exc
    if response.is_error:
        raise _http_error(provider_name, response)
    try:
        body = response.json()
    except ValueError as exc:
        raise ProviderError(
            f"{provider_name} returned invalid JSON",
            kind=ProviderErrorKind.PROVIDER,
            provider_name=provider_name,
            status_code=response.status_code,
        ) from exc
    if not isinstance(body, dict):
        raise ProviderError(
            f"{provider_name} returned a non-object response",
            kind=ProviderErrorKind.PROVIDER,
            provider_name=provider_name,
            status_code=response.status_code,
        )
    return body


_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_INVALID_ESCAPE_RE = re.compile(r'\\([^"\\/bfnrtu])')
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f]")

_log = logging.getLogger(__name__)


def _repair_json(text: str) -> str:
    """Best-effort repair of common JSON glitches from LLM output."""
    repaired = _TRAILING_COMMA_RE.sub(r"\1", text)
    repaired = _INVALID_ESCAPE_RE.sub(r"\\\\\1", repaired)
    repaired = _CONTROL_CHAR_RE.sub(lambda m: f"\\u{ord(m.group()):04x}", repaired)
    if repaired.rstrip().endswith("\\"):
        repaired = repaired.rstrip()[:-1]
    return repaired


def _parse_arguments(value: Any, *, provider_name: str) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if value is None:
        return {}
    if isinstance(value, str):
        if not value.strip():
            return {}
        for attempt, text in enumerate((value, _repair_json(value))):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                if attempt > 0:
                    _log.warning("%s: repaired malformed tool arguments JSON", provider_name)
                return parsed
        _log.warning(
            "%s: malformed tool arguments, falling back to empty object: %.200s",
            provider_name,
            value,
        )
        return {}
    _log.warning(
        "%s: non-object tool arguments (type=%s), falling back to empty object",
        provider_name,
        type(value).__name__,
    )
    return {}


_MAX_TOOL_CALLS_PER_RESPONSE = 32


def _cap_tool_calls(calls: Sequence[ToolCall]) -> tuple[ToolCall, ...]:
    """Truncate a response's tool calls to the wire-compat per-response cap."""

    capped = tuple(calls[:_MAX_TOOL_CALLS_PER_RESPONSE])
    if len(calls) > len(capped):
        _log.warning(
            "truncating tool calls from %d to %d per response",
            len(calls),
            len(capped),
        )
    return capped


def _delta_field(value: Any, key: str) -> Any:
    """Read ``key`` from a mapping delta or an SDK-style attribute object."""

    if isinstance(value, Mapping):
        return value.get(key)
    return getattr(value, key, None)


def _reasoning_text(value: Any) -> str | None:
    """Reasoning text from a delta/message, accepting either wire spelling.

    Compatible gateways variously expose reasoning as ``reasoning_content``
    (DeepSeek-style) or ``reasoning``; accept both, preferring the former.
    """

    for key in ("reasoning_content", "reasoning"):
        text = _delta_field(value, key)
        if isinstance(text, str) and text:
            return text
    return None


def _openai_message_tool_calls(message: Any, *, provider_name: str) -> tuple[ToolCall, ...]:
    """Extract tool calls from a non-streaming message tolerantly.

    Accepts SDK-style objects or plain mappings, flattened or ``function``-
    nested shapes, and missing/``None`` ids (a fresh id is generated) instead
    of failing the whole turn on one malformed entry.
    """

    raw_calls = _delta_field(message, "tool_calls") or ()
    calls: list[ToolCall] = []
    for raw_call in raw_calls:
        function = _delta_field(raw_call, "function")
        name = _delta_field(function, "name") or _delta_field(raw_call, "name")
        if not isinstance(name, str) or not name:
            _log.warning("%s: dropping nameless tool call", provider_name)
            continue
        raw_arguments = _delta_field(function, "arguments")
        if raw_arguments is None:
            raw_arguments = _delta_field(raw_call, "arguments")
        kwargs: dict[str, Any] = {
            "name": name,
            "arguments": _parse_arguments(raw_arguments, provider_name=provider_name),
        }
        call_id = _delta_field(raw_call, "id") or _delta_field(raw_call, "tool_call_id")
        if isinstance(call_id, str) and call_id:
            kwargs["tool_call_id"] = call_id
        calls.append(ToolCall(**kwargs))
    return _cap_tool_calls(calls)


def _observation_content(observation: ToolObservation) -> str:
    if observation.ok:
        return observation.content
    return json.dumps(
        {"ok": False, "content": observation.content, "error": observation.error},
        ensure_ascii=False,
    )


def _injected_context_content(item: InjectedContext) -> str:
    return f"[injected_context:{item.source}]\n{item.content}"


_NATIVE_IMAGE_MEDIA_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_NATIVE_FILE_MEDIA_TYPES = {"application/pdf", "text/plain", "text/markdown"}


def _message_attachments(message: Message) -> tuple[dict[str, str], ...]:
    raw = message.provider_metadata.get("attachments")
    if raw is None or isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Sequence):
        return ()
    attachments: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "attachment").strip()
        media_type = str(item.get("media_type") or "text/plain").strip()
        if not name or not media_type:
            continue
        attachment = {"name": name, "media_type": media_type}
        for field in ("content", "uri", "data_base64"):
            value = item.get(field)
            if isinstance(value, str) and value.strip():
                attachment[field] = value.strip()
                break
        if len(attachment) > 2:
            attachments.append(attachment)
    return tuple(attachments)


def _attachment_fallback_text(attachment: Mapping[str, str]) -> str:
    payload = attachment.get("content")
    if payload is None:
        payload = f"(file reference: {attachment.get('uri', attachment.get('name'))})"
    return f"[attachment:{attachment['name']}; media_type={attachment['media_type']}]\n{payload}"


def _data_url(media_type: str, data_base64: str) -> str:
    return f"data:{media_type};base64,{data_base64}"


def _openai_user_content(message: Message) -> str | list[dict[str, Any]]:
    attachments = _message_attachments(message)
    if not attachments:
        return message.content or ""
    content: list[dict[str, Any]] = []
    if message.content:
        content.append({"type": "text", "text": message.content})
    fallback: list[str] = []
    for attachment in attachments:
        media_type = attachment["media_type"]
        data_base64 = attachment.get("data_base64")
        uri = attachment.get("uri")
        if media_type in _NATIVE_IMAGE_MEDIA_TYPES and data_base64:
            content.append(
                {"type": "image_url", "image_url": {"url": _data_url(media_type, data_base64)}}
            )
        elif media_type in _NATIVE_IMAGE_MEDIA_TYPES and uri:
            content.append({"type": "image_url", "image_url": {"url": uri}})
        else:
            fallback.append(_attachment_fallback_text(attachment))
    if fallback:
        content.append({"type": "text", "text": "\n\n".join(fallback)})
    return content or ""


def _responses_user_content(message: Message) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = []
    if message.content:
        content.append({"type": "input_text", "text": message.content})
    fallback: list[str] = []
    for attachment in _message_attachments(message):
        media_type = attachment["media_type"]
        data_base64 = attachment.get("data_base64")
        uri = attachment.get("uri")
        if media_type in _NATIVE_IMAGE_MEDIA_TYPES and data_base64:
            content.append({"type": "input_image", "image_url": _data_url(media_type, data_base64)})
        elif media_type in _NATIVE_IMAGE_MEDIA_TYPES and uri:
            content.append({"type": "input_image", "image_url": uri})
        elif media_type in _NATIVE_FILE_MEDIA_TYPES and uri:
            content.append({"type": "input_file", "file_url": uri})
        else:
            fallback.append(_attachment_fallback_text(attachment))
    if fallback:
        content.append({"type": "input_text", "text": "\n\n".join(fallback)})
    return content or [{"type": "input_text", "text": ""}]


def _anthropic_user_content(message: Message) -> str | list[dict[str, Any]]:
    attachments = _message_attachments(message)
    if not attachments:
        return message.content or ""
    content: list[dict[str, Any]] = []
    if message.content:
        content.append({"type": "text", "text": message.content})
    fallback: list[str] = []
    for attachment in attachments:
        media_type = attachment["media_type"]
        data_base64 = attachment.get("data_base64")
        if media_type in _NATIVE_IMAGE_MEDIA_TYPES and data_base64:
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": data_base64,
                    },
                }
            )
        else:
            fallback.append(_attachment_fallback_text(attachment))
    if fallback:
        content.append({"type": "text", "text": "\n\n".join(fallback)})
    return content or ""


def _gemini_user_parts(message: Message) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    if message.content:
        parts.append({"text": message.content})
    fallback: list[str] = []
    for attachment in _message_attachments(message):
        media_type = attachment["media_type"]
        data_base64 = attachment.get("data_base64")
        uri = attachment.get("uri")
        if media_type in _NATIVE_IMAGE_MEDIA_TYPES and data_base64:
            parts.append({"inline_data": {"mime_type": media_type, "data": data_base64}})
        elif media_type in _NATIVE_IMAGE_MEDIA_TYPES and uri:
            parts.append({"file_data": {"mime_type": media_type, "file_uri": uri}})
        else:
            fallback.append(_attachment_fallback_text(attachment))
    if fallback:
        parts.append({"text": "\n\n".join(fallback)})
    return parts


def _openai_tools(tools: Sequence[ToolDefinition]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.input_schema,
            },
        }
        for tool in tools
    ]


def _openai_messages(messages: Sequence[ConversationItem]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in messages:
        if isinstance(item, ToolObservation):
            result.append(
                {
                    "role": "tool",
                    "tool_call_id": item.tool_call_id,
                    "content": _observation_content(item),
                }
            )
            continue
        if isinstance(item, InjectedContext):
            result.append({"role": "user", "content": _injected_context_content(item)})
            continue
        content = _openai_user_content(item) if item.role == "user" else item.content
        message: dict[str, Any] = {"role": item.role, "content": content}
        if item.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.tool_call_id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, ensure_ascii=False),
                    },
                }
                for call in item.tool_calls
            ]
        result.append(message)
    return result


class ScriptedModel:
    """Deterministic provider for contract tests and offline agent runs."""

    provider_name = "scripted"
    protocol = ModelProtocol.SCRIPTED
    capabilities = ModelCapabilities(
        tool_calling=True,
        streaming=False,
        structured_output=False,
    )

    def __init__(
        self,
        turns: Iterable[ModelTurn | ProviderError],
        *,
        model_id: str = "scripted",
    ) -> None:
        self.model_id = model_id
        self._turns = deque(turns)
        self.calls: list[tuple[tuple[ConversationItem, ...], tuple[ToolDefinition, ...]]] = []

    async def complete(
        self,
        messages: Sequence[ConversationItem],
        tools: Sequence[ToolDefinition] = (),
    ) -> ModelTurn:
        self.calls.append((tuple(messages), tuple(tools)))
        if not self._turns:
            raise ProviderError(
                "scripted model has no remaining turns",
                kind=ProviderErrorKind.PROVIDER,
                provider_name=self.provider_name,
            )
        result = self._turns.popleft()
        if isinstance(result, ProviderError):
            raise result
        return result

    async def aclose(self) -> None:
        """No-op lifecycle hook matching real providers."""


def _inject_tool_instructions(
    native_messages: list[dict[str, Any]],
    tool_instructions: str,
) -> None:
    """Append in-band tool instructions to the first system message (in-place).

    If no system message exists, a new one is prepended to the list.
    """
    for msg in native_messages:
        if msg.get("role") == "system":
            existing = msg.get("content") or ""
            msg["content"] = f"{existing}\n\n{tool_instructions}" if existing else tool_instructions
            return
    native_messages.insert(0, {"role": "system", "content": tool_instructions})


class OpenAICompatibleModel:
    """Adapter for OpenAI and compatible Chat Completions endpoints."""

    provider_name = "openai-compatible"
    protocol = ModelProtocol.OPENAI_CHAT

    def __init__(
        self,
        *,
        model: str,
        key: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        client: Any | None = None,
        capabilities: ModelCapabilities | None = None,
        supports_tool_calling: bool | None = None,
        provider_name: str = "openai-compatible",
        extra_body: Mapping[str, Any] | None = None,
        max_tokens: int | None = None,
        user_message_prefix: str | None = None,
        dialect: Dialect | None = None,
    ) -> None:
        validated_base_url = _validated_openai_base_url(base_url)
        if key is not None and api_key is not None:
            raise ValueError("pass key or api_key, not both")
        supplied_api_key = api_key if api_key is not None else key
        if supplied_api_key is not None and not supplied_api_key.strip():
            raise ValueError("api_key cannot be blank")
        is_loopback = validated_base_url is not None and _is_loopback_base_url(validated_base_url)
        if not supplied_api_key and client is None and not is_loopback:
            raise ValueError("key or api_key is required when client is not supplied")
        self.provider_name = provider_name
        self.model_id = model
        self.capabilities = _capabilities(capabilities, supports_tool_calling)
        self._extra_body = dict(extra_body or {})
        if max_tokens is not None and max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        self._max_tokens = max_tokens
        if user_message_prefix is not None and not user_message_prefix.strip():
            raise ValueError("user_message_prefix cannot be blank")
        self._user_message_prefix = user_message_prefix
        reserved = {"model", "messages", "tools"}.intersection(self._extra_body)
        if reserved:
            raise ValueError(
                f"extra_body cannot override canonical request fields: {sorted(reserved)}"
            )
        self._owns_client = client is None
        self._dialect = dialect
        self.last_cache_trace: ProviderCacheTrace | None = None
        self._client = client or AsyncOpenAI(
            # OpenAI-compatible local servers such as Ollama do not authenticate,
            # while the SDK requires a non-empty value. This placeholder is only
            # synthesized for an explicit loopback endpoint.
            api_key=supplied_api_key or "local-openai-compatible",
            base_url=validated_base_url,
            # Retries are handled uniformly by AgentRunner._complete_model_with_retry
            # (bounded attempts, exponential backoff, model.retry events); the
            # SDK's built-in retries would multiply upstream requests and bypass
            # that audit trail.
            max_retries=0,
        )

    async def _create_completion(self, request: dict[str, Any]) -> Any:
        return await self._client.chat.completions.create(**request)

    async def complete(
        self,
        messages: Sequence[ConversationItem],
        tools: Sequence[ToolDefinition] = (),
    ) -> ModelTurn:
        # When an in-band dialect is active and tools are requested, convert
        # the conversation so the model sees tool calls/results as XML text
        # and receives tool definitions inside the system prompt instead of
        # the native ``tools`` request field.
        if self._dialect is not None and tools:
            excluded = self._dialect.excluded_tools
            inband_tools = tuple(t for t in tools if t.name not in excluded)
        else:
            inband_tools = ()
        if inband_tools:
            encoded_messages = encode_inband_history(messages, self._dialect)
            native_messages = _openai_messages(encoded_messages)
            # Inject dialect tool instructions into (or after) the system message.
            tool_instructions = self._dialect.tool_instructions(inband_tools)
            _inject_tool_instructions(native_messages, tool_instructions)
        else:
            native_messages = _openai_messages(messages)

        if self._user_message_prefix:
            for message in native_messages:
                if message.get("role") == "user" and isinstance(message.get("content"), str):
                    message["content"] = f"{self._user_message_prefix}{message['content']}"
                    break
        request: dict[str, Any] = {
            "model": self.model_id,
            "messages": native_messages,
        }
        if tools and not inband_tools:
            request["tools"] = _openai_tools(tools)
        if self._extra_body:
            request["extra_body"] = dict(self._extra_body)
        if self._max_tokens is not None:
            request["max_tokens"] = self._max_tokens
        request = apply_provider_cache_defaults(
            self.provider_name,
            request,
            tuple(messages),
            tuple(tools),
            namespace="looplane-openai",
        )
        self.last_cache_trace = provider_cache_trace(self.provider_name, request)
        try:
            response = await self._create_completion(request)
        except (APIConnectionError, APITimeoutError, APIStatusError) as exc:
            status_code = getattr(exc, "status_code", None)
            response_value = getattr(exc, "response", None)
            headers = getattr(response_value, "headers", {})
            kind = _error_kind(status_code)
            if isinstance(exc, (APIConnectionError, APITimeoutError)):
                kind = ProviderErrorKind.RETRYABLE
            raise ProviderError(
                _apply_error_hint(f"{self.provider_name} request failed: {exc}"),
                kind=kind,
                provider_name=self.provider_name,
                status_code=status_code,
                retry_after_seconds=_retry_after(headers),
            ) from exc
        choices = getattr(response, "choices", None)
        if not choices:
            raise ProviderError(
                "openai-compatible response contained no choices",
                kind=ProviderErrorKind.RETRYABLE,
                provider_name=self.provider_name,
            )
        choice = choices[0]
        message = choice.message

        # Extract tool calls — either from in-band XML parsing or native provider response.
        if inband_tools and message.content:
            calls = _cap_tool_calls(
                tuple(self._dialect.parse_tool_calls(message.content, inband_tools))
            )
        else:
            calls = _openai_message_tool_calls(message, provider_name=self.provider_name)

        raw_usage = getattr(response, "usage", None)
        details = getattr(raw_usage, "prompt_tokens_details", None)
        completion_details = getattr(raw_usage, "completion_tokens_details", None)
        usage = Usage(
            input_tokens=getattr(raw_usage, "prompt_tokens", 0) or 0,
            output_tokens=getattr(raw_usage, "completion_tokens", 0) or 0,
            cached_input_tokens=getattr(details, "cached_tokens", 0) or 0,
            reasoning_tokens=getattr(completion_details, "reasoning_tokens", 0) or 0,
            provider_total_tokens=getattr(raw_usage, "total_tokens", None),
        )
        finish_reason = getattr(choice, "finish_reason", None)
        if inband_tools and calls:
            finish_reason = "tool_calls"
        content = message.content
        local_model = self.provider_name in {"muse-local", "qwen4-local"}
        if not content and not local_model:
            content = _reasoning_text(message) or content
        if not content and not calls and local_model:
            raise ProviderError(
                f"{self.model_id} returned no visible text or tool calls",
                kind=ProviderErrorKind.RETRYABLE,
                provider_name=self.provider_name,
            )
        return ModelTurn(
            content=content,
            tool_calls=calls,
            usage=usage,
            finish_reason=finish_reason,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.close()


class _HttpModel:
    provider_name: str

    def __init__(self, client: httpx.AsyncClient | None) -> None:
        self._owns_client = client is None
        self._http = client or httpx.AsyncClient(timeout=60.0)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()


class ResponsesModel(_HttpModel):
    """OpenAI Responses API adapter for endpoints that do not offer Chat Completions.

    Motivated by opencode Zen's muse-spark models, which are responses-only and
    whose /chat/completions passthrough returns 500 (2026-08-24 incident). The
    translation mirrors codex_oauth.OpenAICodexResponsesModel but speaks plain
    request/response JSON instead of Codex's authenticated SSE stream.
    """

    provider_name = "openai-responses"
    protocol = ModelProtocol.OPENAI_RESPONSES

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        client: httpx.AsyncClient | None = None,
        supports_tool_calling: bool | None = None,
        capabilities: ModelCapabilities | None = None,
        allow_custom_endpoint: bool = False,
        max_output_tokens: int = 4096,
    ) -> None:
        validated_base_url = _validated_native_base_url(
            base_url,
            official_base_url="https://api.openai.com/v1",
            allow_custom_endpoint=allow_custom_endpoint,
        )
        super().__init__(client)
        if max_output_tokens < 1:
            raise ValueError("max_output_tokens must be positive")
        self.model_id = model
        self._api_key = api_key
        self.base_url = validated_base_url
        self.max_output_tokens = max_output_tokens
        self.capabilities = _capabilities(capabilities, supports_tool_calling)
        self.last_cache_trace: ProviderCacheTrace | None = None

    async def complete(
        self,
        messages: Sequence[ConversationItem],
        tools: Sequence[ToolDefinition] = (),
    ) -> ModelTurn:
        instructions, native_input = _responses_input(messages)
        payload: dict[str, Any] = {
            "model": self.model_id,
            "input": native_input,
            "max_output_tokens": self.max_output_tokens,
        }
        if instructions:
            payload["instructions"] = instructions
        if tools:
            payload["tools"] = _responses_tools(tools)
        payload = apply_provider_cache_defaults(
            self.provider_name,
            payload,
            tuple(messages),
            tuple(tools),
            namespace="looplane-responses",
        )
        self.last_cache_trace = provider_cache_trace(self.provider_name, payload)
        body = await _post_json(
            self._http,
            provider_name=self.provider_name,
            url=f"{self.base_url}/responses",
            headers={"authorization": f"Bearer {self._api_key}"},
            payload=payload,
        )
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        calls: list[ToolCall] = []
        for item in body.get("output", ()):
            if not isinstance(item, dict):
                continue
            if item.get("type") == "message":
                for content in item.get("content", ()):
                    if isinstance(content, dict) and content.get("type") == "output_text":
                        text = content.get("text")
                        if isinstance(text, str):
                            text_parts.append(text)
            elif item.get("type") == "reasoning":
                for key in ("content", "summary"):
                    for part in item.get(key, ()) or ():
                        if isinstance(part, dict):
                            text = part.get("text")
                            if isinstance(text, str):
                                reasoning_parts.append(text)
            elif item.get("type") == "function_call":
                call = _responses_tool_call(item)
                if call is not None:
                    calls.append(call)
        capped_calls = _cap_tool_calls(calls)
        content = "".join(text_parts) or None
        if content is None and not capped_calls:
            content = "".join(reasoning_parts) or None
        if content is None and not capped_calls:
            raise ProviderError(
                "responses API output contained no assistant output",
                kind=ProviderErrorKind.PROVIDER,
                provider_name=self.provider_name,
            )
        raw_usage = body.get("usage") or {}
        input_details = raw_usage.get("input_tokens_details", {})
        output_details = raw_usage.get("output_tokens_details", {})
        finish_reason = (
            "tool_calls"
            if capped_calls
            else "length"
            if (body.get("incomplete_details") or {}).get("reason") == "max_output_tokens"
            else "stop"
        )
        return ModelTurn(
            content=content,
            tool_calls=capped_calls,
            usage=Usage(
                input_tokens=int(raw_usage.get("input_tokens", 0) or 0),
                output_tokens=int(raw_usage.get("output_tokens", 0) or 0),
                cached_input_tokens=int((input_details or {}).get("cached_tokens", 0) or 0),
                reasoning_tokens=int((output_details or {}).get("reasoning_tokens", 0) or 0),
                provider_total_tokens=raw_usage.get("total_tokens"),
            ),
            finish_reason=finish_reason,
        )


def _responses_input(
    messages: Sequence[ConversationItem],
) -> tuple[str | None, list[dict[str, Any]]]:
    """Canonical items → (instructions, responses ``input`` items)."""

    instructions: list[str] = []
    result: list[dict[str, Any]] = []
    for item in messages:
        if isinstance(item, ToolObservation):
            result.append(
                {
                    "type": "function_call_output",
                    "call_id": item.tool_call_id,
                    "output": _observation_content(item),
                }
            )
        elif isinstance(item, InjectedContext):
            result.append(
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": _injected_context_content(item)}],
                }
            )
        elif item.role == "system":
            instructions.append(item.content or "")
        elif item.role == "user":
            result.append(
                {
                    "role": "user",
                    "content": _responses_user_content(item),
                }
            )
        else:
            if item.content:
                result.append(
                    {
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": item.content}],
                    }
                )
            for call in item.tool_calls:
                result.append(
                    {
                        "type": "function_call",
                        "call_id": call.tool_call_id,
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, ensure_ascii=False),
                    }
                )
    return "\n\n".join(instructions) or None, result


def _responses_tools(tools: Sequence[ToolDefinition]) -> list[dict[str, Any]]:
    # Responses API flattens the Chat Completions ``function`` wrapper one level.
    return [
        {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.input_schema,
        }
        for tool in tools
    ]


def _responses_tool_call(item: Mapping[str, Any]) -> ToolCall | None:
    """Parse one Responses function-call item tolerantly.

    Malformed or non-object arguments coerce to ``{}`` for this call only
    (mirroring :func:`_parse_arguments` in the other dialects) instead of
    failing the whole turn; nameless items are dropped. A missing
    ``call_id``/``id`` falls back to a generated id rather than ``"None"``.
    """

    name = item.get("name")
    if not isinstance(name, str) or not name:
        _log.warning("openai-responses: dropping nameless function call")
        return None
    kwargs: dict[str, Any] = {
        "name": name,
        "arguments": _parse_arguments(
            item.get("arguments", "{}"),
            provider_name="openai-responses",
        ),
    }
    call_id = item.get("call_id") or item.get("id")
    if isinstance(call_id, str) and call_id:
        kwargs["tool_call_id"] = call_id
    elif call_id is not None:
        kwargs["tool_call_id"] = str(call_id)
    return ToolCall(**kwargs)


class AnthropicModel(_HttpModel):
    """Native Anthropic Messages API adapter."""

    provider_name = "anthropic"
    protocol = ModelProtocol.ANTHROPIC_MESSAGES

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        max_tokens: int = 4096,
        base_url: str = "https://api.anthropic.com",
        anthropic_version: str = "2023-06-01",
        client: httpx.AsyncClient | None = None,
        supports_tool_calling: bool | None = None,
        capabilities: ModelCapabilities | None = None,
        allow_custom_endpoint: bool = False,
        thinking_budget_tokens: int | None = None,
    ) -> None:
        validated_base_url = _validated_native_base_url(
            base_url,
            official_base_url="https://api.anthropic.com",
            allow_custom_endpoint=allow_custom_endpoint,
        )
        super().__init__(client)
        self.model_id = model
        self._api_key = api_key
        self.max_tokens = max_tokens
        self.base_url = validated_base_url
        self.anthropic_version = anthropic_version
        self.capabilities = _capabilities(capabilities, supports_tool_calling)
        self.last_cache_trace: ProviderCacheTrace | None = None
        self.thinking_budget_tokens: int | None = thinking_budget_tokens

    async def complete(
        self,
        messages: Sequence[ConversationItem],
        tools: Sequence[ToolDefinition] = (),
    ) -> ModelTurn:
        system, native_messages = _anthropic_messages(messages)
        payload: dict[str, Any] = {
            "model": self.model_id,
            "max_tokens": self.max_tokens,
            "messages": native_messages,
        }
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                }
                for tool in tools
            ]
        if self.thinking_budget_tokens is not None:
            payload["thinking"] = {
                "type": "enabled",
                "budget_tokens": self.thinking_budget_tokens,
            }
        payload = apply_provider_cache_defaults(
            self.provider_name,
            payload,
            tuple(messages),
            tuple(tools),
            namespace="looplane-anthropic",
        )
        self.last_cache_trace = provider_cache_trace(self.provider_name, payload)
        body = await _post_json(
            self._http,
            provider_name=self.provider_name,
            url=f"{self.base_url}/v1/messages",
            headers={
                "x-api-key": self._api_key,
                "anthropic-version": self.anthropic_version,
            },
            payload=payload,
        )
        blocks = body.get("content", [])
        text = "".join(block.get("text", "") for block in blocks if block.get("type") == "text")
        anthropic_calls: list[ToolCall] = []
        for block in blocks:
            if block.get("type") != "tool_use":
                continue
            name = block.get("name")
            if not isinstance(name, str) or not name:
                _log.warning("%s: dropping nameless tool_use block", self.provider_name)
                continue
            kwargs: dict[str, Any] = {
                "name": name,
                "arguments": _parse_arguments(
                    block.get("input", {}),
                    provider_name=self.provider_name,
                ),
            }
            block_id = block.get("id")
            if isinstance(block_id, str) and block_id:
                kwargs["tool_call_id"] = block_id
            elif block_id is not None:
                kwargs["tool_call_id"] = str(block_id)
            anthropic_calls.append(ToolCall(**kwargs))
        calls = _cap_tool_calls(anthropic_calls)
        if not text and not calls:
            text = "".join(
                block.get("thinking") or block.get("text") or ""
                for block in blocks
                if block.get("type") == "thinking"
            )
        raw_usage = body.get("usage") or {}
        cached_read = raw_usage.get("cache_read_input_tokens", 0)
        cached_created = raw_usage.get("cache_creation_input_tokens", 0)
        inclusive_input = raw_usage.get("input_tokens", 0) + cached_read + cached_created
        output_tokens = raw_usage.get("output_tokens", 0)
        return ModelTurn(
            content=text or None,
            tool_calls=calls,
            usage=Usage(
                input_tokens=inclusive_input,
                output_tokens=output_tokens,
                cached_input_tokens=cached_read,
                provider_total_tokens=raw_usage.get(
                    "total_tokens", inclusive_input + output_tokens
                ),
            ),
            finish_reason=body.get("stop_reason"),
        )


def _anthropic_messages(
    messages: Sequence[ConversationItem],
) -> tuple[str | None, list[dict[str, Any]]]:
    system_parts: list[str] = []
    result: list[dict[str, Any]] = []
    for item in messages:
        if isinstance(item, ToolObservation):
            result.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": item.tool_call_id,
                            "content": _observation_content(item),
                            "is_error": not item.ok,
                        }
                    ],
                }
            )
        elif isinstance(item, InjectedContext):
            result.append(
                {
                    "role": "user",
                    "content": _injected_context_content(item),
                }
            )
        elif item.role == "system":
            system_parts.append(item.content or "")
        elif item.role == "assistant" and item.tool_calls:
            content: list[dict[str, Any]] = []
            if item.content:
                content.append({"type": "text", "text": item.content})
            content.extend(
                {
                    "type": "tool_use",
                    "id": call.tool_call_id,
                    "name": call.name,
                    "input": call.arguments,
                }
                for call in item.tool_calls
            )
            result.append({"role": "assistant", "content": content})
        else:
            content = _anthropic_user_content(item) if item.role == "user" else item.content
            result.append({"role": item.role, "content": content})
    return "\n\n".join(system_parts) or None, result


class GeminiModel(_HttpModel):
    """Native Google Gemini generateContent adapter."""

    provider_name = "gemini"
    protocol = ModelProtocol.GEMINI_GENERATE_CONTENT

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        client: httpx.AsyncClient | None = None,
        supports_tool_calling: bool | None = None,
        capabilities: ModelCapabilities | None = None,
        allow_custom_endpoint: bool = False,
    ) -> None:
        validated_base_url = _validated_native_base_url(
            base_url,
            official_base_url="https://generativelanguage.googleapis.com/v1beta",
            allow_custom_endpoint=allow_custom_endpoint,
        )
        super().__init__(client)
        self.model_id = model
        self._api_key = api_key
        self.base_url = validated_base_url
        self.capabilities = _capabilities(capabilities, supports_tool_calling)

    async def complete(
        self,
        messages: Sequence[ConversationItem],
        tools: Sequence[ToolDefinition] = (),
    ) -> ModelTurn:
        system, contents = _gemini_messages(messages)
        payload: dict[str, Any] = {"contents": contents}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": tool.input_schema,
                        }
                        for tool in tools
                    ]
                }
            ]
        body = await _post_json(
            self._http,
            provider_name=self.provider_name,
            url=f"{self.base_url}/models/{self.model_id}:generateContent",
            headers={"x-goog-api-key": self._api_key},
            payload=payload,
        )
        candidates = body.get("candidates") or []
        if not candidates:
            raise ProviderError(
                "gemini response contained no candidates",
                kind=ProviderErrorKind.PROVIDER,
                provider_name=self.provider_name,
            )
        candidate = candidates[0]
        parts = (candidate.get("content") or {}).get("parts") or []
        text = "".join(part.get("text", "") for part in parts if "text" in part)
        calls: list[ToolCall] = []
        for part in parts:
            function_call = part.get("functionCall")
            if function_call:
                function_metadata = {
                    key: value
                    for key, value in function_call.items()
                    if key not in {"name", "args"}
                }
                part_metadata = {
                    key: value for key, value in part.items() if key not in {"functionCall", "text"}
                }
                provider_metadata = {
                    "gemini": {
                        "function_call": function_metadata,
                        "part": part_metadata,
                    }
                }
                tool_call_id = function_call.get("id")
                call_arguments: dict[str, Any] = {
                    "name": str(function_call["name"]),
                    "arguments": _parse_arguments(
                        function_call.get("args", {}), provider_name=self.provider_name
                    ),
                    "provider_metadata": provider_metadata,
                }
                if tool_call_id:
                    call_arguments["tool_call_id"] = str(tool_call_id)
                calls.append(ToolCall(**call_arguments))
        raw_usage = body.get("usageMetadata") or {}
        reasoning_tokens = raw_usage.get("thoughtsTokenCount", 0)
        output_tokens = raw_usage.get("candidatesTokenCount", 0) + reasoning_tokens
        return ModelTurn(
            content=text or None,
            tool_calls=_cap_tool_calls(calls),
            usage=Usage(
                input_tokens=raw_usage.get("promptTokenCount", 0),
                output_tokens=output_tokens,
                cached_input_tokens=raw_usage.get("cachedContentTokenCount", 0),
                reasoning_tokens=reasoning_tokens,
                provider_total_tokens=raw_usage.get("totalTokenCount"),
            ),
            finish_reason=candidate.get("finishReason"),
        )


def _gemini_messages(
    messages: Sequence[ConversationItem],
) -> tuple[str | None, list[dict[str, Any]]]:
    system_parts: list[str] = []
    result: list[dict[str, Any]] = []
    for item in messages:
        if isinstance(item, ToolObservation):
            result.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionResponse": {
                                "id": item.tool_call_id,
                                "name": item.name,
                                "response": {
                                    "ok": item.ok,
                                    "content": item.content,
                                    "error": item.error,
                                },
                            }
                        }
                    ],
                }
            )
        elif isinstance(item, InjectedContext):
            result.append(
                {
                    "role": "user",
                    "parts": [{"text": _injected_context_content(item)}],
                }
            )
        elif item.role == "system":
            system_parts.append(item.content or "")
        else:
            parts = _gemini_user_parts(item) if item.role == "user" else []
            if item.role != "user" and item.content:
                parts.append({"text": item.content})
            parts.extend(_gemini_tool_call_part(call) for call in item.tool_calls)
            result.append({"role": "model" if item.role == "assistant" else "user", "parts": parts})
    return "\n\n".join(system_parts) or None, result


def _gemini_tool_call_part(call: ToolCall) -> dict[str, Any]:
    metadata = call.provider_metadata.get("gemini", {})
    function_call = dict(metadata.get("function_call", {}))
    function_call.update({"name": call.name, "args": call.arguments})
    part = dict(metadata.get("part", {}))
    part["functionCall"] = function_call
    return part


class WorkersAIModel(_HttpModel):
    """Cloudflare Workers AI REST adapter for text-generation models."""

    provider_name = "workers-ai"
    protocol = ModelProtocol.WORKERS_AI_RUN

    def __init__(
        self,
        *,
        account_id: str,
        api_token: str,
        model: str,
        base_url: str = "https://api.cloudflare.com/client/v4",
        client: httpx.AsyncClient | None = None,
        supports_tool_calling: bool | None = None,
        capabilities: ModelCapabilities | None = None,
        allow_custom_endpoint: bool = False,
    ) -> None:
        validated_base_url = _validated_native_base_url(
            base_url,
            official_base_url="https://api.cloudflare.com/client/v4",
            allow_custom_endpoint=allow_custom_endpoint,
        )
        super().__init__(client)
        self.account_id = account_id
        self._api_token = api_token
        self.model_id = model
        self.base_url = validated_base_url
        self.capabilities = _capabilities(capabilities, supports_tool_calling)

    async def complete(
        self,
        messages: Sequence[ConversationItem],
        tools: Sequence[ToolDefinition] = (),
    ) -> ModelTurn:
        if tools and not self.capabilities.tool_calling:
            raise ProviderError(
                f"Workers AI model {self.model_id!r} is not configured for tool calling",
                kind=ProviderErrorKind.INVALID_REQUEST,
                provider_name=self.provider_name,
            )
        payload: dict[str, Any] = {"messages": _openai_messages(messages)}
        if tools:
            payload["tools"] = _openai_tools(tools)
        body = await _post_json(
            self._http,
            provider_name=self.provider_name,
            url=f"{self.base_url}/accounts/{self.account_id}/ai/run/{self.model_id}",
            headers={"authorization": f"Bearer {self._api_token}"},
            payload=payload,
        )
        if body.get("success") is False:
            raise _workers_envelope_error(body)
        result = body.get("result", body)
        if not isinstance(result, dict):
            raise ProviderError(
                "Workers AI returned a non-object result",
                kind=ProviderErrorKind.PROVIDER,
                provider_name=self.provider_name,
            )
        calls = _cap_tool_calls(
            tuple(_workers_tool_call(call) for call in (result.get("tool_calls") or ()))
        )
        raw_usage = result.get("usage") or body.get("usage") or {}
        content = result.get("response") or result.get("text")
        return ModelTurn(
            content=content,
            tool_calls=calls,
            usage=Usage(
                input_tokens=raw_usage.get("prompt_tokens", raw_usage.get("input_tokens", 0)),
                output_tokens=raw_usage.get("completion_tokens", raw_usage.get("output_tokens", 0)),
                provider_total_tokens=raw_usage.get("total_tokens"),
            ),
            finish_reason=result.get("finish_reason"),
        )


def _workers_tool_call(call: Mapping[str, Any]) -> ToolCall:
    function = call.get("function") or call
    tool_call_id = call.get("id") or call.get("tool_call_id")
    arguments: dict[str, Any] = {
        "name": str(function["name"]),
        "arguments": _parse_arguments(
            function.get("arguments", {}),
            provider_name="workers-ai",
        ),
    }
    if tool_call_id:
        arguments["tool_call_id"] = str(tool_call_id)
    return ToolCall(**arguments)


def _workers_envelope_error(body: Mapping[str, Any]) -> ProviderError:
    errors = body.get("errors") or ()
    first = errors[0] if isinstance(errors, list) and errors else {}
    if not isinstance(first, Mapping):
        first = {}
    code = first.get("code")
    try:
        numeric_code = int(code) if code is not None else None
    except (TypeError, ValueError):
        numeric_code = None
    if numeric_code == 7505:
        kind = ProviderErrorKind.RATE_LIMIT
    elif numeric_code in {7502, 7504, 7506}:
        kind = ProviderErrorKind.INVALID_REQUEST
    elif numeric_code in {10000, 9106, 9109}:
        kind = ProviderErrorKind.AUTH
    else:
        kind = ProviderErrorKind.PROVIDER
    result_info = body.get("result_info")
    if not isinstance(result_info, Mapping):
        result_info = {}
    request_id = (
        body.get("request_id")
        or body.get("ray_id")
        or first.get("request_id")
        or result_info.get("request_id")
    )
    return ProviderError(
        f"Workers AI request failed: {errors}",
        kind=kind,
        provider_name="workers-ai",
        provider_code=code,
        request_id=str(request_id) if request_id else None,
    )
