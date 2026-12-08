import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.build import live_preview


class LivePreviewTest(unittest.TestCase):
    def test_asset_route_excludes_debugger_and_traversal(self):
        for asset in ("index.html", "main.dart.js", "packages/app/main.dart.lib.js", "assets/fonts/test.ttf"):
            self.assertTrue(live_preview.safe_asset(asset), asset)
        for asset in ("../main.dart.js", "assets/../source.dart", "assets/%2e%2e/test.js",
                      "$dwdsSseHandler", "debug/ws", ".hidden.js", "lib/main.dart"):
            self.assertFalse(live_preview.safe_asset(asset), asset)

    def test_rejected_restart_restores_previous_dart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous, candidate = root / "previous", root / "next"
            for project, sources in ((previous, {"main.dart": "previous", "old.dart": "old"}),
                                     (candidate, {"main.dart": "broken", "new.dart": "new"})):
                (project / "lib").mkdir(parents=True)
                (project / "pubspec.lock").touch()
                for name, source in sources.items():
                    (project / "lib" / name).write_text(source)
            session = Mock(project=previous)
            session.restart.side_effect = [live_preview.LiveCompileError("rejected"), None]

            with self.assertRaisesRegex(live_preview.LiveCompileError, "rejected"):
                live_preview.restart_from(session, candidate)

            restored = {item.name: item.read_text() for item in (previous / "lib").iterdir()}
            self.assertEqual(restored, {"main.dart": "previous", "old.dart": "old"})
            self.assertEqual(session.restart.call_count, 2)
            session.close.assert_not_called()

    def test_preview_falls_back_when_live_session_ends_or_revision_moves(self):
        with tempfile.TemporaryDirectory() as directory:
            previews = Path(directory) / ".previews"
            (previews / "compiled/web").mkdir(parents=True)
            (previews / "compiled/web/index.html").touch()
            live_preview._atomic_json(
                previews.parent / ".live-editor/apps/app.json",
                {"preview": "live", "version": "revision"},
            )
            with patch.object(live_preview, "live_available", return_value=True):
                self.assertEqual(live_preview.current_preview(previews, "app", "revision", "compiled"), "live")
                self.assertEqual(live_preview.current_preview(previews, "app", "new", "compiled"), "compiled")
            with patch.object(live_preview, "live_available", return_value=False):
                self.assertEqual(live_preview.current_preview(previews, "app", "revision", "compiled"), "compiled")
