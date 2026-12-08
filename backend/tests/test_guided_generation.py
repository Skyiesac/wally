import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError

from app.build.style_theme import THEME_PATH, attach_default_theme, has_style_theme, render_theme
from app.build.template_manager import FLUTTER_TEMPLATE_DIR, ProjectConfig, TemplateManager
from app.generation.orchestrator import GenerationRequest
from app.generation.requirements import (
    ClarificationPlan, ClarificationRequest, ProjectRequirements, clarify_requirements,
)
from app.generation.styles import STYLES, StyleId
from app.llm.base import LLMProvider


class FakeProvider(LLMProvider):
    def __init__(self, text):
        self.generate = AsyncMock(return_value=text)

    async def generate(self, prompt, system_prompt):
        raise NotImplementedError

    async def generate_stream(self, prompt, system_prompt):
        raise NotImplementedError
        yield


def question(text):
    return {
        "question": text,
        "options": [{"label": label, "description": f"Use {label.lower()} behavior"}
                    for label in ("Solo", "Small team", "Large group")],
    }


class GuidedRequirementsTest(unittest.IsolatedAsyncioTestCase):
    async def analyze(self, payload, project=None, **settings):
        provider = FakeProvider(payload)
        request = ClarificationRequest(prompt="Create an app for scheduling pickups.",
                                       provider="openai", api_key="test", **settings)
        with patch("app.generation.requirements.get_provider", return_value=provider):
            result = await clarify_requirements(request, project)
        return result, provider

    async def test_initial_questions_and_auto_style_use_one_structured_call(self):
        payload = {"questions": [question("Who will schedule pickups?"), question("How are pickups assigned?")],
                   "style_id": "professional"}
        result, provider = await self.analyze(json.dumps(payload), style="auto")
        self.assertTrue(result.available)
        self.assertEqual(len(result.questions), 2)
        self.assertEqual(result.style_id, StyleId.PROFESSIONAL)
        provider.generate.assert_awaited_once()
        self.assertIn('"ClarificationOption"', provider.generate.await_args.args[1])

    async def test_detailed_requests_bypass_and_selected_preset_takes_precedence(self):
        result, provider = await self.analyze('{"questions":[],"style_id":"retro"}', style="luxury")
        self.assertTrue(result.available)
        self.assertEqual(result.questions, [])
        self.assertIsNone(result.style_id)
        self.assertEqual(json.loads(provider.generate.await_args.args[0])["style_selection"], "luxury")

    async def test_followup_can_ask_one_question_and_has_the_saved_requirements(self):
        project = {"requirements": {"style_id": "luxury"}, "original_request": "A ride scheduler"}
        response, provider = await self.analyze(
            json.dumps({"questions": [question("Who should be able to reschedule?")], "style_id": None}),
            project=project,
        )
        self.assertEqual(len(response.questions), 1)
        self.assertEqual(json.loads(provider.generate.await_args.args[0])["project"], project)

    async def test_bad_json_or_invalid_initial_question_count_allows_fallback(self):
        for raw in ("Here is your result", json.dumps({"questions": [question("Who is it for?")], "style_id": None})):
            with self.subTest(raw=raw):
                result, _ = await self.analyze(raw)
                self.assertFalse(result.available)
                self.assertEqual(result.questions, [])

    async def test_schema_rejects_duplicate_choices(self):
        item = question("Who is it for?")
        item["options"][1]["label"] = "solo"
        with self.assertRaises(ValidationError):
            ClarificationPlan.model_validate({"questions": [item], "style_id": None})


class StylePresetTest(unittest.TestCase):
    def test_generation_includes_requirements_without_replacing_the_request(self):
        req = GenerationRequest(prompt="Build a cream-colored planner", api_key="test", requirements=ProjectRequirements(
            style_id="futuristic", answers=[{"question":"Who uses it?","answer":"Students"}],
        ))
        prompt = req.generation_prompt()
        self.assertIn("Build a cream-colored planner", prompt)
        self.assertIn("Students", prompt)
        self.assertIn("#64DCEA", prompt)
        self.assertIn("Explicit user instructions", prompt)
        self.assertIn("Theme.of(context)", prompt)

    def test_registry_styles_are_wired_into_the_compiled_entry_point(self):
        with TemporaryDirectory() as directory:
            original = Path(FLUTTER_TEMPLATE_DIR, "lib/main.dart").read_text()
            self.assertEqual(attach_default_theme("custom navigation"), "custom navigation")
            for style_id in StyleId:
                with self.subTest(style=style_id):
                    config = ProjectConfig(
                        app_name="Fixture", package_name="fixture.app", description="",
                        generated_code="class Fixture extends StatelessWidget { const Fixture({super.key}); }",
                        component_name="Fixture", version="1.0.0", build_number=1,
                        style_id=style_id,
                    )
                    TemplateManager(FLUTTER_TEMPLATE_DIR).prepare_project(config, directory)
                    main = Path(directory, "lib/main.dart").read_text()
                    theme = Path(directory, THEME_PATH).read_text()
                    self.assertTrue(has_style_theme({"lib/main.dart": main, THEME_PATH: theme}))
                    self.assertEqual(theme, render_theme(style_id))
                    self.assertIn(STYLES[style_id]["colors"]["primary"][1:], theme)
                    self.assertIn("home: const GeneratedWidget()", main)
