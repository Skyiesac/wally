import json
import unittest
from unittest.mock import AsyncMock, patch

from app.generation.project_editor import PatchMatchError, ProjectEditError, propose_edit


def replacement(path, before, after):
    return {"path": path, "action": "replace", "before": before, "after": after}


def plan(*changes):
    return json.dumps({"changes": changes, "summary": "Edited app."})


class ProjectEditRetryTest(unittest.IsolatedAsyncioTestCase):
    async def propose(self, files, provider, diagnostics=""):
        with patch("app.generation.project_editor.get_provider", return_value=provider):
            return await propose_edit(files, [], "Rename the second label", "openai", "test", diagnostics)

    async def test_retries_ambiguous_patch_against_original_files(self):
        path = "lib/generated_app.dart"
        source = "final first = 'Old';\nfinal second = 'Old';\n"
        files = {path: source, "lib/main.dart": "void main() {}\n"}
        provider = AsyncMock()
        provider.generate.side_effect = [
            plan(
                replacement("lib/main.dart", "void main() {}", "void main() { print('Partial'); }"),
                replacement(path, "Old", "New"),
            ),
            plan(replacement(path, "final second = 'Old';", "final second = 'New';")),
        ]

        _, revised = await self.propose(files, provider, diagnostics="Existing Flutter diagnostic")

        self.assertEqual(revised[path], "final first = 'Old';\nfinal second = 'New';\n")
        self.assertEqual(revised["lib/main.dart"], files["lib/main.dart"])
        self.assertEqual(files[path], source)
        self.assertEqual(provider.generate.await_count, 2)
        retry = json.loads(provider.generate.await_args.args[0])
        self.assertEqual(retry["selected_files"][path], source)
        self.assertEqual(retry["selected_files"]["lib/main.dart"], files["lib/main.dart"])
        self.assertEqual(retry["patch_feedback"]["change_number"], 2)
        self.assertIn("more than one", retry["patch_feedback"]["reason"])
        self.assertEqual(retry["validation_feedback"], "Existing Flutter diagnostic")

    async def test_prioritizes_the_failed_file_if_it_was_omitted_from_context(self):
        path = "lib/detail.dart"
        files = {
            "lib/main.dart": "void main() {}",
            "lib/generated_app.dart": "final label = 'rename second label';" + " " * 59_000,
            path: "final label = 'Old';" + " " * 1_500,
        }
        provider = AsyncMock()
        provider.generate.side_effect = [
            plan(replacement(path, "final label = 'Stale';", "final label = 'New';")),
            plan(replacement(path, "final label = 'Old';", "final label = 'New';")),
        ]

        _, revised = await self.propose(files, provider)

        first, retry = [json.loads(call.args[0]) for call in provider.generate.await_args_list]
        self.assertNotIn(path, first["selected_files"])
        self.assertEqual(retry["selected_files"][path], files[path])
        self.assertIn("no exact match", retry["patch_feedback"]["reason"])
        self.assertTrue(revised[path].startswith("final label = 'New';"))

    async def test_repair_includes_diagnostic_lines_from_large_files_and_retries_redundant_reads(self):
        path = "lib/generated_app.dart"
        duplicate = "// generated duplicate\nconst bgCream = 1;\n"
        header = "const bgCream = 1;\n"
        preceding = header + "// app body\n" * 7_000
        source = preceding + duplicate + "void keepApp() {}\n"
        files = {"lib/main.dart": "void main() {}", path: source}
        error_line = preceding.count("\n") + 2
        diagnostic = f"error • The name 'bgCream' is already defined • {path}:{error_line}:7 • duplicate_definition"
        provider = AsyncMock()
        provider.generate.side_effect = [
            json.dumps({"read": [path, "lib/main.dart"]}),
            plan(replacement(path, duplicate, "")),
        ]

        _, revised = await self.propose(files, provider, diagnostic)

        first, retry = [json.loads(call.args[0]) for call in provider.generate.await_args_list]
        self.assertNotIn(path, first["selected_files"])
        excerpts = first["source_excerpts"][path]
        self.assertEqual(excerpts[0]["start_line"], 1)
        self.assertIn(header, excerpts[0]["source"])
        self.assertIn(duplicate, excerpts[-1]["source"])
        self.assertLessEqual(excerpts[-1]["start_line"], error_line)
        self.assertLessEqual(sum(len(excerpt["source"]) for excerpt in excerpts), 16_000)
        self.assertEqual(retry["read_feedback"]["already_supplied"], [path, "lib/main.dart"])
        self.assertEqual(retry["validation_feedback"], diagnostic)
        self.assertEqual(revised[path], preceding + "void keepApp() {}\n")

    async def test_retries_when_an_edit_requests_a_nonexistent_file(self):
        files = {"lib/main.dart": "void main() {}"}
        provider = AsyncMock()
        provider.generate.side_effect = [
            json.dumps({"read": ["lib/entry.dart"]}),
            plan(replacement("lib/main.dart", "void main() {}", "void main() { print('Updated'); }")),
        ]
        _, revised = await self.propose(files, provider)
        self.assertIn("Updated", revised["lib/main.dart"])
        feedback = json.loads(provider.generate.await_args.args[0])["read_feedback"]
        self.assertEqual(feedback["unavailable"], ["lib/entry.dart"])

    async def test_a_second_mismatch_stops_without_guessing_at_overlapping_matches(self):
        path = "lib/generated_app.dart"
        files = {path: "final label = 'aaaa';"}
        provider = AsyncMock()
        provider.generate.return_value = plan(replacement(path, "aaa", "New"))

        with self.assertRaises(PatchMatchError):
            await self.propose(files, provider)

        self.assertEqual(provider.generate.await_count, 2)
        self.assertEqual(files[path], "final label = 'aaaa';")

    async def test_other_validation_errors_still_stop_immediately(self):
        provider = AsyncMock()
        provider.generate.return_value = plan(replacement("android/build.gradle", "old", "new"))

        with self.assertRaisesRegex(ProjectEditError, "cannot edit"):
            await self.propose({}, provider)

        provider.generate.assert_awaited_once()
