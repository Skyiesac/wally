import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
