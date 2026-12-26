"""OpenAI-compatible adapter for the local Qwen4 Metal server."""

from collections.abc import Sequence

import httpx
from openai import AsyncOpenAI

from looplane import qwen4_local
from looplane.contracts import ConversationItem, Message, ModelTurn, ToolDefinition, ToolObservation
from looplane.models import OpenAICompatibleModel, ProviderError, ProviderErrorKind
from looplane.thinking_levels import effective_level


class Qwen4Model(OpenAICompatibleModel):
    def __init__(self, model: str, thinking_level: str | None = None) -> None:
        if model != qwen4_local.MODEL_ID:
            raise ValueError("Qwen4 Local supports only qwen4-35b-a3b")
        client = AsyncOpenAI(
            api_key="local-only",
            organization="",
            project="",
            base_url=qwen4_local.BASE_URL,
            max_retries=0,
            http_client=httpx.AsyncClient(trust_env=False, timeout=600),
        )
        super().__init__(
            model=model,
            provider_name="qwen4-local",
            supports_tool_calling=True,
            base_url=qwen4_local.BASE_URL,
            client=client,
            max_tokens=4096,
        )
        self.set_effort(thinking_level)

    def set_effort(self, level: str | None) -> None:
        effort = effective_level(self.provider_name, level, "balanced")
        self._extra_body["chat_template_kwargs"] = {
            "enable_thinking": effort != "off",
            "reasoning_effort": effort,
        }

    async def complete(
        self, messages: Sequence[ConversationItem], tools: Sequence[ToolDefinition] = ()
    ) -> ModelTurn:
        try:
            await qwen4_local.ensure_started()
        except (OSError, RuntimeError, httpx.HTTPError) as exc:
            raise ProviderError(
                str(exc), kind=ProviderErrorKind.PROVIDER, provider_name=self.provider_name
            ) from exc
        last = messages[-1] if messages else None
        if (
            isinstance(last, ToolObservation)
            and last.ok
            and last.name
            in {
                "replace_text",
                "apply_patch",
                "create_file",
            }
        ):
            messages = [
                *messages,
                Message(
                    role="system",
                    content=(
                        "If the requested work is complete, summarize it now. Looplane runs "
                        "declared checks after your reply. Do not repeat them via shell unless "
                        "explicitly requested or needed for diagnosis. Never claim "
                        "unobserved results."
                    ),
                ),
            ]
        return await super().complete(messages, tools)
