import asyncio
import json
import logging
import re
from copy import deepcopy
from typing import AsyncGenerator

from anthropic import APIConnectionError as AnthropicConnectionError
from anthropic import APITimeoutError as AnthropicTimeoutError
from httpx import RequestError, TimeoutException
from openai import APIConnectionError as OpenAIConnectionError
from openai import APITimeoutError as OpenAITimeoutError
from pydantic import BaseModel

from app.config import settings
from app.llm.prompts import FLUTTER_SYSTEM_PROMPT, PREVIEW_SYSTEM_PROMPT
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


class GenerationResult(BaseModel):
    success: bool
    generated_code: str | None
    validation_result: ValidationResult | None
    preview_spec: dict | None = None
    attempts: int
    errors: list[str]
    provider_used: str


ALLOWED_ELEMENT_TYPES = {"heading", "text", "stat", "list", "input", "progress", "image", "button"}
ALLOWED_ACTION_EFFECTS = {"navigate", "append", "toggle", "increment", "decrement"}
PROVIDER_NAMES = {"openai": "OpenAI", "anthropic": "Anthropic", "gemini": "Gemini"}
logger = logging.getLogger("uvicorn.error")
PREVIEW_TIMEOUT_SECONDS = 12
GENERIC_COUNTER_LABELS = {
    "counter", "tap to count", "tap counter", "tap to interact", "interactions", "increment", "decrement",
}
COUNTER_UPDATE_PATTERN = re.compile(
    r"\b_?(?:count(?:er)?|taps)\s*(?:\+\+|--|[+-]=|=\s*\w+\s*[+-]\s*1\b)"
)
COUNTER_TEXT_PATTERN = re.compile(r"""['"](?:counter|tap to count|tap counter|interactions)\b""", re.IGNORECASE)
PREVIEW_COLORS = {
    "primary_color": "#6750A4",
    "accent_color": "#EADDFF",
    "background_color": "#F7F7FA",
    "surface_color": "#FFFFFF",
    "text_color": "#211F28",
}
WIDGET_CLASS_START_PATTERN = re.compile(
    r"(?:(?:final|base|sealed|interface|abstract|mixin)\s+)*class\s+\w+(?:<[^>]+>)?\s+extends\s+"
    r"(?:StatelessWidget|StatefulWidget)\b"
)


class GenerationOrchestrator:
    def __init__(self) -> None:
        pass

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        """Main generation method with refinement loop."""
        current_prompt = request.prompt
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
                    preview_spec = await self._generate_preview_spec(
                        provider=provider,
                        prompt=request.prompt,
                        generated_code=cleaned_code,
                        component_name=validation.component_name,
                    )
                    return GenerationResult(
                        success=True,
                        generated_code=cleaned_code,
                        validation_result=validation,
                        preview_spec=preview_spec,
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
                    f"Original request: {request.prompt}\n\n"
                    f"Generate corrected Flutter code that fixes these issues."
                )
                current_prompt = refinement_prompt
        except Exception as error:
            errors = [self._provider_error_message(request.provider, error)]
        return GenerationResult(
            success=False,
            generated_code=None,
            validation_result=validation,
            preview_spec=None,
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
        logger.warning(
            "%s generation failed (status=%s, error=%s)",
            name,
            status if isinstance(status, int) else "unavailable",
            type(provider_error).__name__,
        )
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
        async for chunk in provider.generate_stream(request.prompt, FLUTTER_SYSTEM_PROMPT):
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

    async def _generate_preview_spec(
        self,
        provider,
        prompt: str,
        generated_code: str,
        component_name: str | None,
    ) -> dict | None:
        """Request a preview plan for the validated Flutter code."""
        preview_prompt = (
            f"Flutter widget class: {component_name or 'Unknown'}\n\n"
            f"Generated Flutter code:\n{generated_code}\n\n"
            f"Original user prompt for context:\n{prompt}\n\n"
            f"Return the JSON preview plan now."
        )
        try:
            async with asyncio.timeout(PREVIEW_TIMEOUT_SECONDS):
                raw_preview = await provider.generate(preview_prompt, PREVIEW_SYSTEM_PROMPT)
            parsed = self._parse_json_object(raw_preview)
            return self._sanitize_preview_spec(parsed, generated_code)
        except TimeoutError:
            logger.info("Review preview exceeded %s seconds", PREVIEW_TIMEOUT_SECONDS)
            return None
        except Exception:
            return None

    @staticmethod
    def _parse_json_object(raw: str) -> dict:
        fence_match = re.search(r"```(?:json)?\s*(.*?)```", raw, re.DOTALL)
        if fence_match:
            raw = fence_match.group(1)
        start = raw.find("{")
        end = raw.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise ValueError("Preview response did not contain a JSON object")
        parsed = json.loads(raw[start : end + 1])
        if not isinstance(parsed, dict):
            raise ValueError("Preview response must be a JSON object")
        return parsed

    @staticmethod
    def _clean_id(value: object, fallback: str) -> str:
        text = re.sub(r"[^a-z0-9_]+", "_", str(value or "").lower()).strip("_")
        return text or fallback

    def _sanitize_preview_spec(self, raw: dict, generated_code: str) -> dict | None:
        spec = deepcopy(raw)
        theme = spec.get("theme") if isinstance(spec.get("theme"), dict) else {}
        screens = spec.get("screens") if isinstance(spec.get("screens"), list) else []
        clean_screens: list[dict] = []
        counter_supported = bool(
            COUNTER_UPDATE_PATTERN.search(generated_code) or COUNTER_TEXT_PATTERN.search(generated_code)
        )

        for screen_index, screen in enumerate(screens[:3]):
            if not isinstance(screen, dict):
                continue
            screen_id = self._clean_id(screen.get("id"), f"screen_{screen_index + 1}")
            title = str(screen.get("title") or "Preview")[:50]
            if not counter_supported and title.strip().casefold() in GENERIC_COUNTER_LABELS:
                continue
            elements = screen.get("elements") if isinstance(screen.get("elements"), list) else []
            actions = screen.get("actions") if isinstance(screen.get("actions"), list) else []
            clean_elements: list[dict] = []
            clean_actions: list[dict] = []

            for element_index, element in enumerate(elements[:8]):
                if not isinstance(element, dict):
                    continue
                element_type = str(element.get("type") or "text").lower()
                if element_type not in ALLOWED_ELEMENT_TYPES:
                    continue
                label = str(element.get("label") or "")[:80]
                if not counter_supported and label.strip().casefold() in GENERIC_COUNTER_LABELS:
                    continue
                items = element.get("items") if isinstance(element.get("items"), list) else []
                clean_elements.append(
                    {
                        "id": self._clean_id(element.get("id"), f"element_{element_index + 1}"),
                        "type": element_type,
                        "label": label,
                        "value": str(element.get("value") or "")[:120],
                        "items": [str(item)[:80] for item in items[:6]],
                        "action_id": self._clean_id(element.get("action_id"), ""),
                    }
                )

            element_types = {element["id"]: element["type"] for element in clean_elements}
            for action_index, action in enumerate(actions[:4]):
                if not isinstance(action, dict):
                    continue
                effect = str(action.get("effect") or "").lower()
                if effect not in ALLOWED_ACTION_EFFECTS:
                    continue
                label = str(action.get("label") or "")[:40]
                if not counter_supported and label.strip().casefold() in GENERIC_COUNTER_LABELS:
                    continue
                target = self._clean_id(action.get("target"), "")
                input_id = self._clean_id(action.get("input_id"), "")
                target_type = element_types.get(target)
                if effect == "append" and (target_type != "list" or element_types.get(input_id) != "input"):
                    continue
                if effect == "toggle" and target_type not in {"text", "stat"}:
                    continue
                if effect in {"increment", "decrement"} and target_type not in {"stat", "progress"}:
                    continue
                clean_actions.append(
                    {
                        "id": self._clean_id(action.get("id"), f"action_{action_index + 1}"),
                        "label": label,
                        "effect": effect,
                        "target": target,
                        "input_id": input_id,
                    }
                )

            if clean_elements:
                clean_screens.append(
                    {
                        "id": screen_id,
                        "title": title,
                        "subtitle": str(screen.get("subtitle") or "")[:100],
                        "elements": clean_elements,
                        "actions": clean_actions,
                    }
                )

        if not clean_screens:
            return None

        screen_ids = {screen["id"] for screen in clean_screens}
        for screen in clean_screens:
            screen["actions"] = [
                action for action in screen["actions"]
                if action["effect"] != "navigate" or action["target"] in screen_ids
            ]
            action_ids = {action["id"] for action in screen["actions"]}
            screen["elements"] = [
                element for element in screen["elements"]
                if element["type"] != "button" or element["action_id"] in action_ids
            ]

        clean_screens = [screen for screen in clean_screens if screen["elements"] or screen["actions"]]
        if not clean_screens:
            return None

        colors = {}
        for key, default in PREVIEW_COLORS.items():
            candidate = theme.get(key)
            colors[key] = (
                candidate
                if isinstance(candidate, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", candidate)
                else default
            )
        app_name = str(spec.get("app_name") or clean_screens[0]["title"])[:50]
        if not counter_supported and app_name.strip().casefold() in GENERIC_COUNTER_LABELS:
            app_name = clean_screens[0]["title"]
        return {
            "app_name": app_name,
            "theme": colors,
            "screens": clean_screens,
        }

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
            if stripped.startswith("import 'dart:"):
                continue
            if "export " in stripped:
                continue
            cleaned_lines.append(line)
        return normalize_generated_dart("\n".join(cleaned_lines).strip())
