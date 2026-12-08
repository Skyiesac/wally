import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from app.llm.providers import GEMINI_FALLBACK_MODELS, GeminiModelUnavailableError, GeminiProvider


class GeminiEditTimeoutTest(unittest.IsolatedAsyncioTestCase):
    def provider(self, model="gemini-3.8-flash", fallback_models=GEMINI_FALLBACK_MODELS):
        async def catalog():
            for name in fallback_models:
                yield SimpleNamespace(name=f"models/{name}", supported_actions=["generateContent"])

        models = SimpleNamespace(generate_content=AsyncMock(), list=AsyncMock(side_effect=catalog))
        with patch("app.llm.providers.genai.Client", return_value=SimpleNamespace(aio=SimpleNamespace(models=models))):
            provider = GeminiProvider("test", model=model, temperature=0.1)
        return provider, models

    async def test_hanging_edit_call_retries_with_a_listed_fallback(self):
        provider, models = self.provider()

        async def generate(**kwargs):
            if kwargs["model"] == provider.model:
                await asyncio.sleep(60)
            return SimpleNamespace(text="fallback edit")

        models.generate_content.side_effect = generate
        with patch("app.llm.providers.GEMINI_EDIT_ATTEMPT_TIMEOUT", 0.01):
            self.assertEqual(await provider.generate("edit request", "instructions"), "fallback edit")
        self.assertEqual(provider.model, GEMINI_FALLBACK_MODELS[0])
        self.assertEqual(models.generate_content.await_count, 2)

    async def test_skips_a_second_unresponsive_model_and_reports_exhaustion(self):
        provider, models = self.provider()
        models.generate_content.side_effect = TimeoutError
        with self.assertRaisesRegex(GeminiModelUnavailableError, "timed out"):
            await provider.generate("edit request", "instructions")
        self.assertEqual(models.generate_content.await_count, 3)

    async def test_a_selected_fallback_can_recover_on_the_next_edit_call(self):
        provider, models = self.provider()
        models.generate_content.side_effect = [
            TimeoutError, SimpleNamespace(text="first"),
            TimeoutError, SimpleNamespace(text="second"),
        ]

        self.assertEqual(await provider.generate("first request", "instructions"), "first")
        self.assertEqual(await provider.generate("next request", "instructions"), "second")
        self.assertEqual(provider.model, GEMINI_FALLBACK_MODELS[1])

    async def test_explicit_model_is_not_switched_on_timeout(self):
        provider, models = self.provider(model="explicit-model")
        models.generate_content.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await provider.generate("edit request", "instructions")
        models.list.assert_not_awaited()
