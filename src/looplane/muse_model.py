"""Local-only Muse adapter for the native Looplane agent."""

from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from typing import Any

import httpx
from openai import AsyncOpenAI
from openai.lib.streaming.chat import ChatCompletionStreamState

from looplane import muse_local, thinking_levels
from looplane.contracts import ConversationItem, Message, ModelTurn, ToolDefinition, ToolObservation
from looplane.models import OpenAICompatibleModel, ProviderError, ProviderErrorKind
from looplane.prompts import CODING_AGENT_SYSTEM_PROMPT, render_tool_prompt_context

# Bind previews to this request only, even when sessions share a provider.
queue_sink: ContextVar[Callable[[bool], Awaitable[None]] | None] = ContextVar(
    "muse_queue", default=None
)
preview_sink: ContextVar[Callable[[str], Awaitable[None]] | None] = ContextVar(
    "muse_preview", default=None
)


def _compact_prompt(
    messages: Sequence[ConversationItem], tools: Sequence[ToolDefinition]
) -> Sequence[ConversationItem]:
    """Reduce only the native stable prefix. Never rewrite project or conversation data."""
    if not messages or not isinstance(first := messages[0], Message) or first.role != "system":
        return messages
    text = first.content or ""
    core = CODING_AGENT_SYSTEM_PROMPT.strip()
    header = "<section name='core_policy' cache='stable'>\n"
    if not text.startswith(header + core + "\n</section>"):
        return messages
    # Keep all policy rules. The examples repeat tool instructions except for direct replies.
    rules, _, rest = core.partition("\nExamples:\n")
    _, separator, style = rest.partition("\nResponse style:")
    if separator:
        core = (
            rules
            + "\nAnswer conversational questions directly without tools.\n"
            + separator
            + style
        )
    core = core.replace(
        "- Run declared checks after changes.",
        "- When the requested changes are complete, return a concise final summary. "
        "The harness runs declared checks automatically with approval and returns failures "
        "for repair. Do not call shell solely for that step or claim success before results. "
        "Run checks manually if the user requests output or diagnosis requires it.",
    )
    suffix = text[len(header + CODING_AGENT_SYSTEM_PROMPT.strip()) :]
    # The schema already supplies each description. Keep planning flags and any planner policy.
    marker = "\n</section>\n\n<section name='tool_policy' cache='stable'>\n"
    # The initial tool index ends at tool_search. Later discoveries append schemas.
    for i, tool in enumerate(tools):
        if tool.name == "tool_search":
            tools = tools[: i + 1]
            break
    index = render_tool_prompt_context(tools)
    if index and suffix.startswith(marker + index):
        flags = render_tool_prompt_context(
            [t.model_copy(update={"description": ""}) for t in tools]
        )
        suffix = marker + flags + suffix[len(marker + index) :]
    # Glimmer renders tool schemas after the first system message. Keep volatile
    # project state and memory after them, at the same role and in original order.
    # Only split at the verified end of the built-in core, never inside project data.
    end = "\n</section>"
    stable = first.model_copy(update={"content": header + core + end})
    remainder = suffix[len(end) :]
    if not remainder.strip():
        return [stable, *messages[1:]]
    result: list[ConversationItem] = [
        stable,
        Message(role="system", content=remainder),
        *messages[1:],
    ]
    last = messages[-1]
    if (
        isinstance(last, ToolObservation)
        and last.ok
        and last.name in {"replace_text", "apply_patch", "create_file"}
    ):
        result.append(
            Message(
                role="system",
                content=(
                    "If the requested work is complete, reply with the change summary now. "
                    "Looplane runs declared checks after your reply and reports failures "
                    "for repair. Do not repeat those checks via shell unless explicitly "
                    "requested or needed for diagnosis. "
                    "Do not claim a check passed before seeing its result."
                ),
            )
        )
    return result


class MuseModel(OpenAICompatibleModel):
    def __init__(self, model: str, base_url: str | None) -> None:
        if model != muse_local.MODEL_ID or base_url not in (None, muse_local.BASE_URL):
            raise ValueError("Muse Local supports only glimmer_1_5 on the local Metal server")
        client = AsyncOpenAI(
            api_key="local-only",
            organization="",
            project="",
            base_url=muse_local.BASE_URL,
            max_retries=0,
            http_client=httpx.AsyncClient(trust_env=False, timeout=600),
        )
        super().__init__(
            model=model,
            provider_name="muse-local",
            supports_tool_calling=True,
            base_url=muse_local.BASE_URL,
            client=client,
            extra_body={
                "reasoning_effort": "low",
                "chat_template_kwargs": {"return_reasoning": False},
            },
            max_tokens=4096,
        )
        self._owns_client = True

    def set_effort(self, level: str | None) -> None:
        self._extra_body["reasoning_effort"] = thinking_levels.effective_level(
            self.provider_name, level, "balanced"
        )

    async def _create_completion(self, request: dict[str, Any]) -> Any:
        emit = preview_sink.get()
        if emit is None:
            return await super()._create_completion(request)

        # Accumulate non-strict tool arguments with the SDK. Only completed calls
        # reach the normal parser, approval policy and execution loop.
        state: ChatCompletionStreamState = ChatCompletionStreamState()
        finished = False
        try:
            stream = await self._client.chat.completions.create(
                **request, stream=True, stream_options={"include_usage": True}
            )
            async with stream:
                async for chunk in stream:
                    if chunk.choices:
                        choice = chunk.choices[0]
                        if choice.finish_reason:
                            finished = choice.finish_reason in ("stop", "tool_calls")
                        if choice.delta.content:
                            await emit(choice.delta.content)
                    state.handle_chunk(chunk)
        except httpx.TransportError as exc:
            raise ProviderError(
                "Muse stream interrupted",
                kind=ProviderErrorKind.RETRYABLE,
                provider_name=self.provider_name,
            ) from exc
        if not finished:
            raise ProviderError(
                "Incomplete Muse stream",
                kind=ProviderErrorKind.RETRYABLE,
                provider_name=self.provider_name,
            )
        return state.get_final_completion()

    async def complete(
        self, messages: Sequence[ConversationItem], tools: Sequence[ToolDefinition] = ()
    ) -> ModelTurn:
        async with muse_local.inference_slot(queue_sink.get()), muse_local.lease():
            return await super().complete(_compact_prompt(messages, tools), tools)
