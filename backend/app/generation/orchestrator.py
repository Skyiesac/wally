import json
import logging
import re
import traceback
from typing import AsyncGenerator

from anthropic import APIConnectionError as AnthropicConnectionError
from anthropic import APITimeoutError as AnthropicTimeoutError
from httpx import RequestError, TimeoutException
from openai import APIConnectionError as OpenAIConnectionError
from openai import APITimeoutError as OpenAITimeoutError
from pydantic import BaseModel, Field

from app.config import settings
from app.generation.requirements import ProjectRequirements
from app.llm.prompts import FLUTTER_SYSTEM_PROMPT
from app.llm.providers import GeminiModelUnavailableError, UnsupportedProviderError, get_provider
from app.validation.validators import ValidationResult, normalize_generated_dart, validate_dart_code


class GenerationRequest(BaseModel):
    prompt: str
    provider: str = "openai"
    api_key: str
    max_refinement_attempts: int = 3
    temperature: float = 0.7
    # Low output budgets frequently truncate complex widgets before build(...).
    max_tokens: int = settings.LLM_MAX_TOKENS
    requirements: ProjectRequirements = Field(default_factory=ProjectRequirements)

    def generation_prompt(self) -> str:
        if not (self.requirements.answers or self.requirements.style_id):
            return self.prompt
        return (
            "Use the application request and its clarified requirements below. Explicit user instructions "
            "take precedence over answers and preset defaults. When a visual preset is present, the app shell "
            "provides its shared Material theme. Use Theme.of(context) for shared colors, typography and controls "
            "across all screens. Centralize any additional spacing, decoration and motion tokens. "
            "Implement explicit custom design choices even when they differ from the preset.\n"
            + json.dumps({"request": self.prompt, **self.requirements.context()}, ensure_ascii=False)
        )


class GenerationResult(BaseModel):
    success: bool
    generated_code: str | None
    validation_result: ValidationResult | None
    attempts: int
    errors: list[str]
    provider_used: str


PROVIDER_NAMES = {"openai": "OpenAI", "anthropic": "Anthropic", "gemini": "Gemini"}
logger = logging.getLogger("uvicorn.error")
WIDGET_CLASS_START_PATTERN = re.compile(
    r"(?:(?:final|base|sealed|interface|abstract|mixin)\s+)*class\s+\w+(?:<[^>]+>)?\s+extends\s+"
    r"(?:StatelessWidget|StatefulWidget)\b"
)


class GenerationOrchestrator:
    def __init__(self) -> None:
        pass

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        """Main generation method with refinement loop."""
        base_prompt = request.generation_prompt()
        current_prompt = base_prompt
        attempts = 0
        errors: list[str] = []
        validation = None
        try:
            provider = get_provider(
                request.provider,
                request.api_key,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
            )
            while attempts < request.max_refinement_attempts:
                attempts += 1
                raw_code = await provider.generate(current_prompt, FLUTTER_SYSTEM_PROMPT)
                cleaned_code = self._clean_code(raw_code)
                validation = validate_dart_code(cleaned_code)
                if validation.is_valid:
                    return GenerationResult(
                        success=True,
                        generated_code=cleaned_code,
                        validation_result=validation,
                        attempts=attempts,
                        errors=[],
                        provider_used=request.provider,
                    )
                # TEMP DIAGNOSTIC — dump raw output for failed attempts so we can
                # see exactly what the model returned. Remove once stable.
                self._dump_failure(raw_code, cleaned_code, validation.errors, request.provider, attempts)
                errors.extend(validation.errors)
                truncation_hint = ""
                if any("Widget build(...) method" in error for error in validation.errors):
                    truncation_hint = (
                        "\nThe previous response appears incomplete or too long: it did not include "
                        "a Widget build(BuildContext context) method. Generate a shorter COMPLETE "
                        "widget under 250 lines. Prefer a single StatelessWidget and StatefulBuilder. "
                        "Put @override Widget build(BuildContext context) near the top of the class.\n"
                    )
                refinement_prompt = (
                    f"The previous code had validation errors:\n"
                    f"{chr(10).join(validation.errors)}\n\n"
                    f"{truncation_hint}\n"
                    f"Original request: {base_prompt}\n\n"
                    f"Generate corrected Flutter code that fixes these issues."
                )
                current_prompt = refinement_prompt
        except Exception as error:
            errors = [self._provider_error_message(request.provider, error)]
        return GenerationResult(
            success=False,
            generated_code=None,
            validation_result=validation,
            attempts=attempts,
            errors=errors or ["Generation returned no valid Flutter code."],
            provider_used=request.provider,
        )

    @staticmethod
    def _provider_error_message(provider: str, error: Exception) -> str:
        if isinstance(error, UnsupportedProviderError):
            return "Choose OpenAI, Anthropic, or Gemini as the provider."
        if isinstance(error, GeminiModelUnavailableError):
            return str(error)

        name = PROVIDER_NAMES.get(provider, "The AI provider")
        provider_error = error.__cause__ if type(error) is ValueError and error.__cause__ else error
        status = getattr(provider_error, "status_code", None) or getattr(provider_error, "code", None)
        reason = str(provider_error).lower()
        frames = traceback.extract_tb(provider_error.__traceback__)
        origin = f"{frames[-1].filename.rsplit('/', 1)[-1]}:{frames[-1].lineno}" if frames else "unavailable"
        logger.warning(
            "%s generation failed (status=%s, error=%s, origin=%s)",
            name,
            status if isinstance(status, int) else "unavailable",
            type(provider_error).__name__,
            origin,
        )
        if "api_key_expired" in reason or re.search(r"\b(?:api key (?:(?:has|is) )?expired|expired api key)\b", reason):
            return f"Your {name} API key has expired. Enter a new key in App settings."
        if status == 401 or "api_key_invalid" in reason or "api key not valid" in reason:
            return f"{name} rejected the API key. Enter a valid key for {name}."
        if status == 402 or any(
            code in reason
            for code in ("insufficient_quota", "billing_hard_limit_reached", "credit balance is too low")
        ):
            return f"{name} reported a billing or quota limit. Check the API project's billing and credits."
        if status == 404 or "model_not_found" in reason:
            return f"{name} could not find the configured model or your API key lacks access to it."
        if status == 403:
            return f"{name} denied access. Check your API key's permissions for the configured model."
        if status == 429:
            return f"{name} rate-limited the request. Wait a moment or check the API project's limits."
        if status in (502, 503, 504, 529):
            return f"{name} is temporarily unavailable (HTTP {status}). Try again in a moment or select another provider."
        if isinstance(provider_error, (OpenAITimeoutError, AnthropicTimeoutError, TimeoutException, TimeoutError)):
            return f"{name} did not respond in time. Try again."
        if isinstance(provider_error, (OpenAIConnectionError, AnthropicConnectionError, RequestError)):
            return f"Wally's backend could not connect to {name}. Check its internet connection."
        if isinstance(status, int):
            return f"{name} rejected the generation request (HTTP {status}). Check the backend terminal for details."
        return f"Wally could not complete the request to {name}. Check the backend terminal for details."

    async def generate_stream(self, request: GenerationRequest) -> AsyncGenerator[str, None]:
        """Streaming generation (no refinement)."""
        provider = get_provider(
            request.provider,
            request.api_key,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
        )
        async for chunk in provider.generate_stream(request.generation_prompt(), FLUTTER_SYSTEM_PROMPT):
            yield chunk

    @staticmethod
    def _dump_failure(
        raw_code: str,
        cleaned_code: str,
        errors: list[str],
        provider: str,
        attempts: int,
    ) -> None:
        """Temporary diagnostic: write failed generation output to a file."""
        try:
            with open("/tmp/wally_raw_output.log", "a") as f:
                f.write(f"\n=== attempt {attempts} ({provider}) ===\n")
                f.write(f"ERRORS: {errors}\n")
                f.write(f"RAW:\n{raw_code}\n\n")
                f.write(f"CLEANED:\n{cleaned_code}\n")
        except Exception:
            pass

    def _clean_code(self, code: str) -> str:
        """Clean generated code: unwrap markdown fences/wrapper text, drop imports."""
        # Models often wrap the answer in ```dart fences, sometimes with a
        # leading explanation. Extract the first fenced block when present.
        fence_match = re.search(r"```(?:dart|flutter)?\s*(.*?)```", code, re.DOTALL)
        if fence_match:
            code = fence_match.group(1)
        else:
            # No fence: drop any prose/comment text before the first import or class
            import_match = re.search(r"import\s+['\"]", code)
            class_match = WIDGET_CLASS_START_PATTERN.search(code)
            matches = [match for match in (import_match, class_match) if match]
            start_match = min(matches, key=lambda match: match.start()) if matches else None
            if start_match:
                code = code[start_match.start():]
        cleaned_lines: list[str] = []
        for line in code.split("\n"):
            stripped = line.lstrip()
            if stripped.startswith("import 'package:flutter/"):
                continue
            if re.match(r"""import\s+['"]dart:""", stripped):
                # Wally's template provides unprefixed math and async imports.
                # Keep explicit aliases because the generated widget can use them.
                if not re.match(r"""import\s+(['"])dart:(?:math|async)\1\s+as\s+\w+\b""", stripped):
                    continue
            if "export " in stripped:
                continue
            cleaned_lines.append(line)
        return normalize_generated_dart("\n".join(cleaned_lines).strip())
