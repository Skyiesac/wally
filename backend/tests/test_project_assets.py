import hashlib
import io
import json
import struct
import tempfile
import zlib
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.api.routes import app_edits, apps, assets, project_exports
from app.build.project_assets import asset_pubspec, referenced_assets, validate_asset
from app.database import Base, get_db
from app.generation.project_editor import ProjectEditError, propose_edit
from app.generation.widget_context import simple_widget_edit, widget_context
from app.models.app_models import AppEdit, AppVersion, ProjectAccess, User
from app.tasks import edit_tasks


def tiny_png(color: int) -> bytes:
    def chunk(name: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes([0, color, 100, 80]))) + chunk(b"IEND", b""))


PNG = tiny_png(20)
PNG_REPLACEMENT = tiny_png(42)
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"><path d="M0 0h4v4z"/></svg>'
CODE = """
class Fixture extends StatelessWidget {
  @override
  Widget build(BuildContext context) => const Scaffold(body: Text('Coffee'));
}
"""


class AssetWorkspaceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        engine = create_engine(f"sqlite:///{directory.name}/wally.db")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(engine)
        with self.sessions.begin() as db:
            db.add(User(id="owner", email="fixture@example.invalid"))

        def database():
            with self.sessions() as db:
                yield db

        app = FastAPI()
        for route in (apps, assets, app_edits, project_exports):
            app.include_router(route.router)
        app.dependency_overrides[get_db] = database
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        worker = patch.object(edit_tasks.settings, "BUILD_USE_CELERY", False)
        environment = patch.object(edit_tasks.settings, "ENVIRONMENT", "development")
        worker.start()
        environment.start()
        self.addCleanup(worker.stop)
        self.addCleanup(environment.stop)
        self.preview_root = Path(directory.name) / "previews"

    def create(self, code=CODE):
        response = self.client.post("/api/apps", json={
            "name": "Fixture", "description": "", "user_id": "owner", "prompt": "A Flutter fixture",
            "component_name": "Fixture", "generated_code": code,
        })
        self.assertEqual(response.status_code, 200, response.text)
        created = response.json()
        path = "/api/apps/" + created["id"]
        headers = {"X-Wally-Project-Key": created["project_key"]}
        return path, headers

    def test_asset_endpoints_validate_access_filenames_and_archive_pinned_content(self):
        path, headers = self.create()
        other, other_headers = self.create()
        self.assertEqual(self.client.get(path + "/assets").status_code, 403)
        self.assertEqual(self.client.get(path + "/project", headers=other_headers).status_code, 403)
        rejected = self.client.post(path + "/assets", params={"name": "../logo.png"}, content=PNG, headers=headers)
        self.assertEqual(rejected.status_code, 422)
        active = self.client.post(path + "/assets", params={"name": "logo.png", "kind": "Logo"}, content=PNG, headers=headers)
        self.assertEqual(active.status_code, 201, active.text)
        asset = active.json()
        asset_url = path + "/assets/" + asset["id"]
        self.assertEqual(self.client.get(other + "/assets/" + asset["id"] + "/content", headers=other_headers).status_code, 404)
        self.assertEqual(self.client.get(asset_url + "/content", headers=headers).content, PNG)
        self.assertFalse(asset["referenced"])
        match = {**headers, "If-Match": f'"{asset["revision"]}"'}
        self.assertEqual(self.client.patch(asset_url, headers=match, json={"name": "new logo.png", "kind": "Logo"}).status_code, 200)
        self.assertEqual(self.client.patch(asset_url, headers=match, json={"name": "stale.png", "kind": "Logo"}).status_code, 409)
        self.assertTrue(app_edits.mentions_asset("Use @logo.png.", "logo.png"))
        self.assertFalse(app_edits.mentions_asset("Use @logo.png.bak", "logo.png"))

        def render(project, *_args, **_kwargs):
            web = project / "build/web"
            web.mkdir(parents=True)
            (web / "index.html").write_text("Flutter preview")
            self.assertEqual((project / asset["path"]).read_bytes(), expected[0])
            self.assertIn(asset["path"], (project / "pubspec.yaml").read_text())

        def workspace():
            return self.client.get(path + "/workspace", headers=headers).json()

        def asset_headers():
            listed = self.client.get(path + "/assets", headers=headers).json()
            return {**headers, "If-Match": f'"{listed[0]["revision"]}"'}

        def submit(action, base=None, **payload):
            return self.client.post(path + "/edits", headers=headers, json={
                "id": str(uuid4()), "action": action, "base_version_id": base or workspace()["version_id"], **payload,
            })

        expected = [PNG]
        with (
            patch.object(edit_tasks, "SessionLocal", self.sessions),
            patch.object(edit_tasks, "PREVIEW_ROOT", self.preview_root),
            patch.object(app_edits, "PREVIEW_ROOT", self.preview_root),
            patch.object(edit_tasks, "stage_preview", side_effect=lambda id_: (self.preview_root / id_).mkdir(parents=True)),
            patch.object(edit_tasks, "_validate_and_render", side_effect=render),
        ):
            initial = workspace()["version_id"]
            source = "import 'package:flutter/material.dart';\n" + CODE.replace(
                "const Scaffold(body: Text('Coffee'))",
                f"Scaffold(body: Image.asset('{asset['path']}'))",
            ) + "\nclass GeneratedWidget extends Fixture {}"
            result = submit("code", path="lib/generated_app.dart", source=source)
            self.assertEqual(result.status_code, 202, result.text)
            used = workspace()["version_id"]
            self.assertNotEqual(used, initial, workspace()["history"])
            self.assertEqual(submit("undo", base=initial).status_code, 409)
            self.assertEqual(self.client.delete(asset_url, headers=asset_headers()).status_code, 409)

            expected[0] = PNG_REPLACEMENT
            replacement = self.client.put(asset_url, headers=asset_headers(), content=expected[0], params={
                "filename": "new.png", "base_version_id": used,
            })
            self.assertEqual(replacement.status_code, 200, replacement.text)
            self.assertNotEqual(workspace()["version_id"], used, workspace()["history"])
            self.assertEqual(self.client.get(asset_url + "/content", headers=headers).content, expected[0])

            expected[0] = PNG
            self.assertEqual(submit("undo").status_code, 202)
            self.assertEqual(self.client.get(asset_url + "/content", headers=headers).content, PNG)
            expected[0] = PNG_REPLACEMENT
            self.assertEqual(submit("redo").status_code, 202)
            self.assertEqual(self.client.get(asset_url + "/content", headers=headers).content, expected[0])
            expected[0] = PNG
            self.assertEqual(submit("restore", version_id=used).status_code, 202)
            self.assertEqual(self.client.get(asset_url + "/content", headers=headers).content, PNG)

            removed = self.client.delete(asset_url, headers=asset_headers(), params={"confirm_referenced": "true"})
            self.assertEqual(removed.status_code, 200)
            archived = self.client.get(path + "/assets", headers=headers).json()[0]
            self.assertTrue(archived["archived"])
            self.assertTrue(archived["referenced"])
            bundle = self.client.get(path + "/source.zip", headers=headers)
            self.assertEqual(bundle.status_code, 200)
            with ZipFile(io.BytesIO(bundle.content)) as exported:
                self.assertEqual(exported.read(asset["path"]), PNG)
                self.assertNotIn("android/local.properties", exported.namelist())

            def github(_client, method, path, body=None):
                return {
                    ("GET", "ref/heads/main"): {"object": {"sha": "head"}},
                    ("GET", "commits/head"): {"tree": {"sha": "root"}},
                    ("POST", "blobs"): {"sha": "blob"},
                    ("POST", "trees"): {"sha": "tree"},
                    ("POST", "commits"): {"sha": "new-commit"},
                    ("PATCH", "refs/heads/main"): {},
                }[(method, path)]

            with patch.object(project_exports, "_github", side_effect=github) as remote:
                response = self.client.post(path + "/github-sync", headers=headers, json={
                    "repository": "owner/repo", "branch": "main", "token": "github_pat_fixture", "revision_id": workspace()["version_id"],
                })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(remote.call_args.args[1:], ("PATCH", "refs/heads/main", {"sha": "new-commit", "force": False}))
            tree = next(call.args[3]["tree"] for call in remote.call_args_list
                        if call.args[1:3] == ("POST", "trees") and "base_tree" not in call.args[3])
            self.assertTrue(any(entry["path"] == asset["path"] and entry["type"] == "blob" for entry in tree))

    def test_asset_references_and_metadata_go_to_the_edit_provider_only_when_attached(self):
        path, headers = self.create()
        first = self.client.post(path + "/assets", params={"name": "logo.png"}, content=PNG, headers=headers).json()
        self.assertIn("id", first, first)
        self.client.post(path + "/assets", params={"name": "product.png"}, content=PNG, headers=headers).raise_for_status()
        version = self.client.get(path + "/workspace", headers=headers).json()["version_id"]
        payload = {"id": str(uuid4()), "action": "edit", "base_version_id": version, "provider": "openai",
                   "api_key": "fixture-key", "prompt": "Can I use @logo.png?"}
        provider = AsyncMock()
        provider.generate_with_images.return_value = json.dumps({"answer": "I can use this logo."})
        with patch.object(edit_tasks, "SessionLocal", self.sessions), patch(
            "app.generation.project_editor.get_provider", return_value=provider,
        ):
            result = self.client.post(path + "/edits", json=payload, headers=headers)
            self.assertEqual(result.status_code, 202, result.text)
        prompt, _, images = provider.generate_with_images.await_args.args
        self.assertEqual([asset["id"] for asset in json.loads(prompt)["referenced_assets"]], [first["id"]])
        self.assertEqual(images, [("image/png", PNG)])
        with self.sessions() as db:
            self.assertEqual(db.get(AppEdit, payload["id"]).status, "success")
            self.assertEqual(len(db.scalars(select(AppVersion)).all()), 1)

    def test_profile_picture_edit_retries_placeholder_and_appends_the_uploaded_asset_to_the_preview(self):
        previous = "CircleAvatar(backgroundImage: NetworkImage('https://example.invalid/old.png'))"
        other = "Image.network('https://example.invalid/keep.png')"
        source = CODE.replace("const Scaffold(body: Text('Coffee'))",
                              f"Scaffold(body: Column(children: [{previous}, {other}]))")
        path, headers = self.create(source)
        asset = self.client.post(path + "/assets", params={"name": "logo.png"}, content=PNG, headers=headers).json()
        version = self.client.get(path + "/workspace", headers=headers).json()["version_id"]
        payload = {"id": str(uuid4()), "action": "edit", "base_version_id": version, "provider": "openai",
                   "api_key": "fixture-key", "prompt": "@logo.png use this as profile picture for me"}

        def plan(after):
            return json.dumps({"changes": [
                {"path": "lib/generated_app.dart", "action": "replace", "before": previous, "after": after},
            ], "summary": "Updated the profile picture."})

        provider = AsyncMock()
        fake = "CircleAvatar(backgroundImage: NetworkImage('https://example.invalid/random.png'))"
        actual = f"CircleAvatar(backgroundImage: AssetImage('{asset['path']}'))"
        provider.generate_with_images.side_effect = [plan(f"{fake} /* '{asset['path']}' */"), plan(actual)]

        def render(project, *_args, **_kwargs):
            dart = (project / "lib/generated_app.dart").read_text()
            self.assertIn(actual, dart)
            self.assertIn(other, dart)
            self.assertNotIn("random.png", dart)
            self.assertEqual((project / asset["path"]).read_bytes(), PNG)
            self.assertIn(asset["path"], (project / "pubspec.yaml").read_text())
            output = project / "build/web"
            output.mkdir(parents=True)
            (output / "index.html").touch()

        with (
            patch.object(edit_tasks, "SessionLocal", self.sessions),
            patch.object(edit_tasks, "PREVIEW_ROOT", self.preview_root),
            patch.object(edit_tasks, "stage_preview", side_effect=lambda id_: (self.preview_root / id_).mkdir(parents=True)),
            patch.object(edit_tasks, "_validate_and_render", side_effect=render) as build,
            patch("app.generation.project_editor.get_provider", return_value=provider),
        ):
            result = self.client.post(path + "/edits", headers=headers, json=payload)
            self.assertEqual(result.status_code, 202, result.text)

            latest = self.client.get(path + "/workspace", headers=headers).json()
            self.assertNotEqual(latest["version_id"], version)
            feedback = json.loads(provider.generate_with_images.await_args.args[0])["asset_feedback"]
            self.assertIn("network image", feedback)

            # Even with a live asset reference, adding another remote source to the
            # avatar must not get through and replace the last working preview.
            replacement = f"CircleAvatar(backgroundImage: AssetImage('{asset['path']}'), foregroundImage: NetworkImage('https://example.invalid/random.png'))"
            proposed = {"changes": [{"path": "lib/generated_app.dart", "action": "replace", "before": actual, "after": replacement}]}
            provider.generate_with_images.side_effect = [json.dumps(proposed), json.dumps({"answer": "Updated the profile picture."})]
            payload = {**payload, "id": str(uuid4()), "base_version_id": latest["version_id"]}
            self.client.post(path + "/edits", headers=headers, json=payload).raise_for_status()
            unchanged = self.client.get(path + "/workspace", headers=headers).json()
            self.assertEqual(unchanged["version_id"], latest["version_id"])
            self.assertEqual(unchanged["preview_id"], latest["preview_id"])
            self.assertEqual(unchanged["history"][-1]["status"], "error")
            build.assert_called_once()

    def test_asset_mentions_stop_before_ai_when_the_file_or_project_access_is_missing(self):
        path, headers = self.create()
        version = self.client.get(path + "/workspace", headers=headers).json()["version_id"]
        payload = {"id": str(uuid4()), "action": "edit", "base_version_id": version, "provider": "openai",
                   "api_key": "fixture-key", "prompt": "@logo.png use this as profile picture for me"}
        missing = self.client.post(path + "/edits", headers=headers, json=payload)
        self.assertEqual(missing.status_code, 422)
        self.assertIn("@logo.png", missing.json()["detail"])
        with self.sessions.begin() as db:
            db.delete(db.get(ProjectAccess, path.rsplit("/", 1)[1]))
        legacy = self.client.post(path + "/edits", json=payload)
        self.assertEqual(legacy.status_code, 403)
        self.assertIn("access key", legacy.json()["detail"])
        with self.sessions() as db:
            self.assertIsNone(db.get(AppEdit, payload["id"]))

    def test_reject_invalid_formats_and_active_svg(self):
        self.assertEqual(validate_asset("logo.svg", SVG), ("logo.svg", "svg"))
        for name, data in (
            ("fake.png", SVG), ("font.otf", b"OTTO"), ("unsafe.svg", b"<svg><script>x</script></svg>"),
            ("external.svg", b'<svg><image href="https://example.invalid/logo.png"/></svg>'),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_asset(name, data)

    def test_assets_and_flutter_font_families_are_declared_only_when_used(self):
        image = {"id": "image", "path": "assets/wally/asset.svg", "family": None, "extension": "svg"}
        font = {"id": "font", "path": "assets/wally/font.ttf", "family": "WallyFont_01", "extension": "ttf"}
        files = {"lib/main.dart": "SvgPicture.asset('assets/wally/asset.svg'); TextStyle(fontFamily: 'WallyFont_01');"}
        manifest = referenced_assets(files, {"image": image, "font": font})
        result = asset_pubspec("dependencies: {}\nflutter: {uses-material-design: true}\n", manifest)
        self.assertIn("flutter_svg:", result)
        self.assertIn("- assets/wally/asset.svg", result)
        self.assertIn("family: WallyFont_01", result)
        self.assertIn("asset: assets/wally/font.ttf", result)
        self.assertNotIn("assets/wally/", asset_pubspec(result, {}))
        with self.assertRaisesRegex(ValueError, "unavailable"):
            referenced_assets({"lib/main.dart": "Image.asset('assets/wally/imaginary.png')"}, {})
        with self.assertRaisesRegex(ValueError, "SvgPicture.asset"):
            referenced_assets({"lib/main.dart": "Image.asset('assets/wally/asset.svg')"}, {"image": image})


class WidgetContextTest(unittest.IsolatedAsyncioTestCase):
    async def test_context_checks_utf16_hash_and_keeps_edit_local(self):
        source = "// ☕ 😀\nText('Old label');\nText('Keep me');"
        files = {"lib/selected.dart": source, "lib/unrelated.dart": "Text('Another');"}
        position = source.index("Text(")
        text = "Text('Old label')"
        start = len(source[:position].encode("utf-16-le")) // 2
        site = {"type": "Text", "path": "lib/selected.dart", "line": 2, "column": 1, "start": start,
                "end": start + len(text), "checksum": hashlib.sha256(source.encode()).hexdigest()}
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "preview" / "web" / "manifest.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps({"selected": site}))
            selected = widget_context(files, manifest, {"widget": "selected"}, "current")
            self.assertEqual(selected["source"], text)
            self.assertEqual(selected["version"], "current")
            with self.assertRaisesRegex(ValueError, "different source version"):
                widget_context({**files, "lib/selected.dart": " " + source}, manifest, {"widget": "selected"}, "current")
        provider = AsyncMock()
        with patch("app.generation.project_editor.get_provider", return_value=provider):
            provider.generate.return_value = json.dumps({
                "changes": [{"path": "lib/selected.dart", "action": "replace", "before": text,
                             "after": "Text('New label')"}],
            })
            _, updated = await propose_edit(files, [], "Rename this", "openai", "fixture", selection=selected)
            self.assertIn("New label", updated["lib/selected.dart"])
            prompt = json.loads(provider.generate.await_args.args[0])
            self.assertEqual(prompt["widget_selection"]["source"], text)
            provider.generate.return_value = json.dumps({
                "changes": [{"path": "lib/selected.dart", "action": "replace", "before": "Text('Keep me')",
                             "after": "Text('Wrong change')"}],
            })
            with self.assertRaisesRegex(ProjectEditError, "did not change the selected"):
                await propose_edit(files, [], "Rename this", "openai", "fixture", selection=selected)

    async def test_simple_replacement_produces_a_deterministic_visual_edit(self):
        asset = {"id": "logo", "name": "logo.png", "path": "assets/wally/logo.png"}
        edit = simple_widget_edit("Replace this image with @logo.png.", "widget", {"logo": asset})
        self.assertEqual(edit, {"operation": "asset", "widget": "widget", "asset": asset})
