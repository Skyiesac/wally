import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.build import visual_preview
from app.build.template_manager import FLUTTER_TEMPLATE_DIR, ProjectConfig, TemplateManager


class EditorMapCacheTest(unittest.TestCase):
    def test_refresh_keeps_only_original_widget_ids_and_matching_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            published = root / ".previews/fixture/web" / visual_preview.MANIFEST
            published.parent.mkdir(parents=True)
            before = json.dumps({"known": {"checksum": "1"}, "stale": {"checksum": "2"}})
            published.write_text(before)
            project = root / "checkout"
            staged = project / ".wally-visual"
            staged.mkdir(parents=True)
            mapped = {"known": {"checksum": "1", "editable": True}}
            (staged / "widgets.json").write_text(json.dumps({
                **mapped, "stale": {"checksum": "3"}, "uncompiled": {"checksum": "1"},
            }))

            with patch.object(visual_preview, "_run") as run:
                visual_preview.refresh_manifest(project, published)

            run.assert_called_once_with(project, "map")
            self.assertEqual(visual_preview.editor_manifest(published), mapped)
            self.assertEqual(published.read_text(), before)
            published.write_text(json.dumps({"another": {"checksum": "4"}}))
            self.assertEqual(visual_preview.editor_manifest(published), {"another": {"checksum": "4"}})


@unittest.skipUnless(shutil.which("flutter"), "requires the local Flutter worker SDK")
class VisualSourceTest(unittest.TestCase):
    def test_resolved_sites_rewrite_only_the_current_dart_source(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            TemplateManager(FLUTTER_TEMPLATE_DIR).prepare_project(ProjectConfig(
                app_name="Visual fixture", package_name="wally.fixture", description="",
                version="1.0.0", build_number=1, component_name="Fixture",
                generated_code="""class Fixture extends StatelessWidget {
  const Fixture({super.key});
  @override
  Widget build(BuildContext context) => const Scaffold(body: FixtureBody());
}""",
                project_files={
                    "lib/fixture_body.dart": """import 'package:flutter/material.dart';

class FixtureBody extends StatelessWidget {
  const FixtureBody({super.key});
  @override
  Widget build(BuildContext context) => StatefulBuilder(builder: (context, setState) => Column(children: [
    Row(children: const [Text('First'), Text('Second', style: TextStyle(fontWeight: FontWeight.bold))]),
    Container(width: 80, height: 60),
    ElevatedButton(onPressed: () => debugPrint('unchanged'), child: const Text('Button')),
    if (true) const Text('Conditional label'),
    Expanded(child: ListView.builder(itemBuilder: (context, index) => const Text('Repeating row'))),
  ]));
}
""",
                },
            ), directory)
            entry = project / "lib/generated_app.dart"
            entry.write_text("import 'fixture_body.dart';\n" + entry.read_text())
            self.flutter(project, "pub", "get", "--offline")

            manifest_path, manifest = self.map_preview(project)
            row = next(key for key, data in manifest.items() if data["type"] == "Row")
            second = next(key for key, data in manifest.items() if any(
                field["id"] == "text" and field["value"] == "Second" for field in data["properties"]
            ))
            self.assertEqual(manifest[second]["parent"], row)
            self.assertEqual(manifest[second]["path"], "lib/fixture_body.dart")
            self.assertEqual(manifest[second]["position"], 1)
            self.assertTrue(manifest[second]["editable"])
            source = (project / manifest[second]["path"]).read_text()
            repeating = next(entry for entry in manifest.values() if
                             "Repeating row" in source[entry["start"]:entry["end"]] and entry["type"] == "Text")
            self.assertFalse(repeating["editable"])
            conditional = next(entry for entry in manifest.values() if any(
                field["id"] == "text" and field["value"] == "Conditional label"
                for field in entry["properties"]
            ))
            self.assertTrue(conditional["editable"])
            self.assertNotEqual(conditional["scope"], manifest[second]["scope"])
            self.assertFalse((project / visual_preview.PROBE).exists())
            self.assertNotIn("_wallyVisual", (project / manifest[second]["path"]).read_text())

            path, changed = visual_preview.change_source(project, manifest_path, {
                "operation": "property", "widget": second, "property": "fontSize", "value": "20",
            })
            self.assertIn("fontWeight: FontWeight.bold, fontSize: 20.0,", changed)
            self.assertIn("onPressed: () => debugPrint('unchanged')", changed)
            (project / path).write_text(changed)
            with self.assertRaisesRegex(visual_preview.VisualEditError, "current preview"):
                visual_preview.change_source(project, manifest_path, {
                    "operation": "property", "widget": second, "property": "text", "value": "Stale map",
                })

            manifest_path, manifest = self.map_preview(project)
            self.assertIn(second, manifest)
            path, changed = visual_preview.change_source(project, manifest_path, {
                "operation": "move", "widget": second, "target": row, "index": 0,
            })
            self.assertLess(changed.index("Text('Second'"), changed.index("Text('First'"))
            (project / path).write_text(changed)
            self.flutter(project, "analyze", "--no-pub", "--no-fatal-warnings", "--no-fatal-infos", "lib")

    def map_preview(self, project):
        originals = visual_preview.instrument(project)
        self.assertTrue(originals)
        visual_preview.restore(project, originals, keep_manifest=True)
        path = project / "web" / visual_preview.MANIFEST
        return path, json.loads(path.read_text())

    def flutter(self, project, *args):
        result = subprocess.run(["flutter", *args], cwd=project, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
