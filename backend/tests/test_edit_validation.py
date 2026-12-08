import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models.app_models import App, AppEdit, AppVersion, User
from app.tasks import edit_tasks


class EditValidationTest(unittest.TestCase):
    def commands_for(self, action, *, dependencies_ready=False, runner="local"):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            web = project / "build/web"
            web.mkdir(parents=True)
            (web / "index.html").touch()
            with (
                patch.object(edit_tasks.settings, "BUILD_RUNNER", runner),
                patch.object(edit_tasks, "_run_preview_command") as run,
                patch.object(edit_tasks, "_compile_preview") as render,
            ):
                edit_tasks._validate_and_render(
                    project, "fixture", action=action, dependencies_ready=dependencies_ready,
                )
            return [call.args[0][-1] for call in run.call_args_list], render.call_args.args[0][-1]

    def test_visual_edit_checks_dart_and_builds_browser_preview_without_packaging(self):
        commands, web = self.commands_for("visual", dependencies_ready=True)
        self.assertEqual(commands, ["flutter analyze --no-pub --no-fatal-infos --no-fatal-warnings lib"])
        self.assertIn("flutter build web --debug", web)
        self.assertIn("--no-wasm-dry-run", web)

    def test_undo_and_redo_skip_android_packaging(self):
        for action in ("undo", "redo"):
            with self.subTest(action=action):
                commands, web = self.commands_for(action)
                self.assertEqual(len(commands), 2)
                self.assertTrue(commands[0].startswith("flutter pub get"))
                self.assertTrue(commands[1].startswith("flutter analyze"))
                self.assertIn("flutter build web", web)

    def test_chat_and_code_changes_do_not_package_android(self):
        for action in ("edit", "code", "restore"):
            with self.subTest(action=action):
                commands, web = self.commands_for(action)
                self.assertFalse(any("build apk" in command for command in commands))
                self.assertIn("flutter build web --debug", web)

    def test_docker_runner_uses_its_compatible_web_build_flags(self):
        _, web = self.commands_for("preview", runner="docker")
        self.assertNotIn("--no-wasm-dry-run", web)

    def test_how_to_question_records_an_answer_without_building_or_creating_a_version(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        sessions = sessionmaker(engine)
        Base.metadata.create_all(engine)
        source = """
class Menu extends StatelessWidget {
  @override
  Widget build(BuildContext context) => const Text('Coffee: 5');
}
"""
        edit_id = str(uuid4())
        with sessions.begin() as db:
            db.add(User(id="owner", email="fixture@example.invalid"))
            db.add(App(id="menu", user_id="owner", name="Menu", package_name="fixture.menu",
                       original_prompt="A menu for my hotel", generated_code=source))
            db.add(AppVersion(id="current", app_id="menu", version_number=1, prompt="A menu for my hotel",
                              generated_code=source, generation_metadata={"preview_id": "working-preview"}))
            db.add(AppEdit(id=edit_id, app_id="menu", base_version_id="current", action="edit",
                           prompt="How can I as an admin change the price?", message="Queued"))

        provider = AsyncMock()
        answer = "The app has no admin price editor. The current price is set in the Dart source."
        provider.generate.return_value = json.dumps({"answer": answer})
        with (
            patch.object(edit_tasks, "SessionLocal", sessions),
            patch("app.generation.project_editor.get_provider", return_value=provider),
            patch.object(edit_tasks, "stage_preview") as stage,
            patch.object(edit_tasks, "_validate_and_render") as render,
        ):
            edit_tasks.edit_app_project.run(edit_id, "openai", "fixture")

        provider.generate.assert_awaited_once()
        stage.assert_not_called()
        render.assert_not_called()
        with sessions() as db:
            job = db.get(AppEdit, edit_id)
            self.assertEqual((job.status, job.message), ("success", answer))
            self.assertEqual(edit_tasks.latest_app_version(db, "menu").id, "current")
            self.assertEqual(db.get(AppVersion, "current").generation_metadata["preview_id"], "working-preview")
