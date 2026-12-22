from typing import Any

from pydantic import BaseModel

from receptionist.config import get_settings
from receptionist.llm.base import REQUEST_TIMEOUT_SECONDS, BaseLLMProvider

_settings = get_settings()


class AnthropicProvider(BaseLLMProvider):
    """Claude provider. Current models reject `temperature`, so it is accepted but not sent."""

    def __init__(self):
        import anthropic
        self.client = anthropic.AsyncAnthropic(
            api_key=_settings.anthropic_api_key, timeout=REQUEST_TIMEOUT_SECONDS, max_retries=1
        )
        self.model = _settings.anthropic_model

    async def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = 1024,
        **kwargs: Any,
    ) -> str:
        system_msg = next((m["content"] for m in messages if m["role"] == "system"), "")
        user_messages = [m for m in messages if m["role"] != "system"]

        response = await self.client.messages.create(
            model=self.model,
            system=system_msg,
            messages=user_messages,
            max_tokens=max_tokens,
        )
        return "".join(block.text for block in response.content if block.type == "text")

    async def structured_complete(
        self,
        messages: list[dict[str, str]],
        schema: type[BaseModel],
        temperature: float = 0.3,
        **kwargs: Any,
    ) -> BaseModel:
        system_msg = next((m["content"] for m in messages if m["role"] == "system"), "")
        user_messages = [m for m in messages if m["role"] != "system"]

        response = await self.client.messages.parse(
            model=self.model,
            system=system_msg,
            messages=user_messages,
            output_format=schema,
            max_tokens=4096,  # thinking tokens count towards this limit
        )
        if response.parsed_output is None:
            raise ValueError(f"No structured output (stop_reason={response.stop_reason})")
        return response.parsed_output
