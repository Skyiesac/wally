import asyncio
import logging
from base64 import b64encode
from typing import AsyncGenerator

from anthropic import AsyncAnthropic
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from httpx import RequestError, TimeoutException
from openai import AsyncOpenAI

from app.config import settings
from .base import ImageInput, LLMProvider

logger = logging.getLogger("uvicorn.error")
GEMINI_DEFAULT_MODELS = {"gemini-3.8-flash", "gemini-flash-latest"}
GEMINI_FALLBACK_MODELS = ("gemini-3.5-flash-lite", "gemini-3.6-flash")
GEMINI_EDIT_ATTEMPT_TIMEOUT = 50
GEMINI_FALLBACK_STATUSES = {403, 404, 408, 503, 504}


class GeminiModelUnavailableError(ValueError):
    """A user-facing summary of Gemini model availability and response codes."""


class OpenAIProvider(LLMProvider):
    def __init__(
        self,
        api_key: str,
        model: str = "gpt-6-luna",
        temperature: float = 0.7,
        max_tokens: int = 2000,
    ):
        self.client = AsyncOpenAI(api_key=api_key)
        self.model = model
        self.temperature = temperature
        self.max_tokens = min(max_tokens, 4096) if model.startswith("gpt-4-turbo") else max_tokens

    def _completion_options(self) -> dict:
        if self.model == "gpt-6-luna":
            return {"reasoning_effort": "none", "max_completion_tokens": self.max_tokens}
        return {"temperature": self.temperature, "max_tokens": self.max_tokens}

    async def generate(self, prompt: str, system_prompt: str) -> str:
        return await self._generate(prompt, system_prompt)

    async def generate_with_images(self, prompt: str, system_prompt: str, images: list[ImageInput]) -> str:
        content = [
            {"type": "text", "text": prompt},
            *[{"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64encode(data).decode('ascii')}"}}
              for mime, data in images],
        ]
        return await self._generate(content, system_prompt)

    async def _generate(self, content: str | list[dict], system_prompt: str) -> str:
        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content},
                ],
                **self._completion_options(),
            )
            return response.choices[0].message.content or ""
        except Exception as e:
            raise ValueError(f"OpenAI generation failed: {e}") from e

    async def generate_stream(self, prompt: str, system_prompt: str) -> AsyncGenerator[str, None]:
        try:
            stream = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
                stream=True,
                **self._completion_options(),
            )
            async for chunk in stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    yield chunk.choices[0].delta.content
        except Exception as e:
            raise ValueError(f"OpenAI streaming failed: {e}") from e


class AnthropicProvider(LLMProvider):
    def __init__(
        self,
        api_key: str,
        model: str = "claude-sonnet-4-6",
        temperature: float = 0.7,
        max_tokens: int = 2000,
    ):
        self.client = AsyncAnthropic(api_key=api_key)
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens

    async def generate(self, prompt: str, system_prompt: str) -> str:
        return await self._generate(prompt, system_prompt)

    async def generate_with_images(self, prompt: str, system_prompt: str, images: list[ImageInput]) -> str:
        content = [
            {"type": "text", "text": prompt},
            *[{"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64encode(data).decode("ascii")}}
              for mime, data in images],
        ]
        return await self._generate(content, system_prompt)

    async def _generate(self, content: str | list[dict], system_prompt: str) -> str:
        try:
            response = await self.client.messages.create(
                model=self.model,
                system=system_prompt,
                messages=[{"role": "user", "content": content}],
                temperature=self.temperature,
                max_tokens=self.max_tokens,
            )
            return "".join(block.text for block in response.content if block.type == "text")
        except Exception as e:
            raise ValueError(f"Anthropic generation failed: {e}") from e

    async def generate_stream(self, prompt: str, system_prompt: str) -> AsyncGenerator[str, None]:
        try:
            stream = await self.client.messages.create(
                model=self.model,
                system=system_prompt,
                messages=[{"role": "user", "content": prompt}],
                temperature=self.temperature,
                max_tokens=self.max_tokens,
                stream=True,
            )
            async for event in stream:
                if event.type == "content_block_delta":
                    yield event.delta.text
        except Exception as e:
            raise ValueError(f"Anthropic streaming failed: {e}") from e


class GeminiProvider(LLMProvider):
    def __init__(
        self,
        api_key: str,
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 2000,
    ):
        # google-generativeai (the old SDK) is end-of-life and returns mangled
        # partial text with Gemini 3 models (see /tmp/wally_raw_output.log —
        # responses cut mid-widget-tree). google-genai is the current SDK.
        self.client = genai.Client(
            api_key=api_key,
            http_options=genai_types.HttpOptions(
                retry_options=genai_types.HttpRetryOptions(
                    attempts=2,
                    initial_delay=1.0,
                    max_delay=2.0,
                    http_status_codes=[503],
                ),
            ),
        )
        self.model = model or settings.GEMINI_MODEL
        self.use_listed_fallbacks = self.model in GEMINI_DEFAULT_MODELS
        self.temperature = temperature
        self.max_tokens = max_tokens

    def _thinking_level(self, model: str) -> genai_types.ThinkingLevel | None:
        # Project edits pass temperature=0.1; Gemini 3 models default to deep
        # thinking that can exceed edit timeouts on multi-hundred-line files.
        if self.temperature <= 0.2 and (model.startswith("gemini-3") or model in GEMINI_DEFAULT_MODELS):
            return genai_types.ThinkingLevel.LOW
        return None

    def _config(
        self,
        system_prompt: str,
        *,
        thinking_level: genai_types.ThinkingLevel | None = None,
    ) -> genai_types.GenerateContentConfig:
        thinking = genai_types.ThinkingConfig(thinking_level=thinking_level) if thinking_level else None
        return genai_types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=self.temperature,
            max_output_tokens=self.max_tokens,
            response_mime_type="text/plain",
            thinking_config=thinking,
        )

    async def _generate_content(
        self,
        model: str,
        prompt: str | list[genai_types.Part],
        system_prompt: str | list[genai_types.Part],
    ) -> genai_types.GenerateContentResponse:
        # Leave time for model discovery and another attempt within the edit job.
        timeout = GEMINI_EDIT_ATTEMPT_TIMEOUT if self.temperature <= 0.2 else None
        async with asyncio.timeout(timeout):
            return await self._request_content(model, prompt, system_prompt)

    async def _request_content(
        self, model: str, prompt: str | list[genai_types.Part], system_prompt: str | list[genai_types.Part],
    ) -> genai_types.GenerateContentResponse:
        thinking_level = self._thinking_level(model)
        config = self._config(system_prompt, thinking_level=thinking_level)
        try:
            return await self.client.aio.models.generate_content(
                model=model, contents=prompt, config=config,
            )
        except genai_errors.APIError as error:
            if thinking_level is not None and error.code == 400 and "thinking" in str(error).lower():
                return await self.client.aio.models.generate_content(
                    model=model, contents=prompt, config=self._config(system_prompt),
                )
            raise

    async def generate_with_images(self, prompt: str | list[genai_types.Part], system_prompt: str | list[genai_types.Part], images: list[ImageInput]) -> str:
        return await self.generate(
            [genai_types.Part.from_text(text=prompt),
             *(genai_types.Part.from_bytes(data=data, mime_type=mime) for mime, data in images)],
            system_prompt,
        )

    async def generate(self, prompt: str | list[genai_types.Part], system_prompt: str | list[genai_types.Part]) -> str:
        model = self.model
        try:
            response = await self._generate_content(model, prompt, system_prompt)
        except (TimeoutError, TimeoutException):
            if not self.use_listed_fallbacks:
                raise
            response = await self._generate_with_listed_model(model, "timed out", prompt, system_prompt)
        except genai_errors.APIError as error:
            if error.code not in GEMINI_FALLBACK_STATUSES or not self.use_listed_fallbacks:
                raise
            response = await self._generate_with_listed_model(model, f"returned HTTP {error.code}", prompt, system_prompt)
        return response.text or ""

    async def _generate_with_listed_model(
        self,
        model: str,
        failure: str,
        prompt: str | list[genai_types.Part],
        system_prompt: str | list[genai_types.Part],
    ) -> genai_types.GenerateContentResponse:
        primary_failure = f"{model} {failure}."
        try:
            async with asyncio.timeout(8):
                catalog = await self.client.aio.models.list()
                available = {
                    entry.name.removeprefix("models/")
                    async for entry in catalog
                    if entry.name and "generateContent" in (entry.supported_actions or [])
                }
        except genai_errors.APIError as error:
            raise GeminiModelUnavailableError(
                f"{primary_failure} Google’s model list returned HTTP {error.code}."
            ) from None
        except (RequestError, TimeoutError):
            raise GeminiModelUnavailableError(
                f"{primary_failure} Wally could not reach Google’s model list."
            ) from None

        primary_listing = "listed by Google" if model in available else "absent from Google’s model list"
        failures = [f"{model} ({failure}, {primary_listing})"]
        fallbacks = [candidate for candidate in GEMINI_FALLBACK_MODELS if candidate != model and candidate in available]
        for candidate in fallbacks:
            logger.warning("Gemini %s %s. Trying listed model %s.", model, failure, candidate)
            try:
                response = await self._generate_content(candidate, prompt, system_prompt)
            except (TimeoutError, TimeoutException):
                failures.append(f"{candidate} (timed out)")
                continue
            except genai_errors.APIError as error:
                if error.code not in GEMINI_FALLBACK_STATUSES:
                    raise
                failures.append(f"{candidate} (HTTP {error.code})")
                continue
            self.model = candidate
            return response

        summary = ", ".join(failures)
        if not fallbacks:
            summary += ". Google listed no supported Flash fallback for this key"
        raise GeminiModelUnavailableError(f"Gemini generation failed on {summary}.")

    async def generate_stream(self, prompt: str, system_prompt: str) -> AsyncGenerator[str, None]:
        try:
            stream = await self.client.aio.models.generate_content_stream(
                model=self.model,
                contents=prompt,
                config=self._config(system_prompt),
            )
            async for chunk in stream:
                if chunk.text:
                    yield chunk.text
        except Exception as e:
            raise ValueError(f"Gemini streaming failed: {e}") from e


class UnsupportedProviderError(ValueError):
    pass


def get_provider(provider_name: str, api_key: str, **kwargs) -> LLMProvider:
    """Factory function returning provider instance."""
    providers = {
        "openai": OpenAIProvider,
        "anthropic": AnthropicProvider,
        "gemini": GeminiProvider,
    }
    if provider_name not in providers:
        raise UnsupportedProviderError(f"Unknown provider: {provider_name}")
    return providers[provider_name](api_key, **kwargs)
