"""Resident Flutter web compilers and their private, read-only asset transports."""
import atexit
import http.client
import json
import logging
import os
import queue
import shutil
import signal
import socket
import socketserver
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid4

from celery.signals import worker_process_init, worker_process_shutdown

from app.build import visual_preview

logger = logging.getLogger(__name__)
IDLE_SECONDS = 600
MAX_SESSIONS = 3
META = "live.json"
LIVE_ACTIONS = {"visual", "text", "undo", "redo"}
_sessions = {}
_worker_lease = threading.Event()


class LivePreviewUnavailable(RuntimeError):
    pass


class LiveCompileError(ValueError):
    pass


def _root(preview_root: Path) -> Path:
    return preview_root.parent / ".live-editor"


def worker_ready(preview_root: Path) -> bool:
    try:
        return time.time() - (_root(preview_root) / "worker-ready").stat().st_mtime < 25
    except OSError:
        return False


@worker_process_init.connect
def _announce_worker(**_):
    from app.config import settings

    def heartbeat():
        marker = Path("/tmp/builds/.live-editor/worker-ready")
        while not _worker_lease.is_set():
            try:
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
            except OSError:
                pass
            _worker_lease.wait(5)

    if settings.BUILD_RUNNER == "local" and shutil.which("flutter"):
        threading.Thread(target=heartbeat, daemon=True).start()


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_bytes())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{uuid4().hex}.json")
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def live_socket(preview: Path) -> Path | None:
    metadata = _read_json(preview / META)
    try:
        session = UUID(metadata["session"]).hex
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    path = _root(preview.parent) / session / "web.sock"
    return path if path.is_socket() else None


def live_available(preview: Path) -> bool:
    path = live_socket(preview)
    if path is None:
        return False
    try:
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(0.3)
            probe.connect(str(path))
        return True
    except OSError:
        return False


def current_preview(preview_root: Path, app_id: str, version_id: str, compiled_id: str | None) -> str | None:
    link = _read_json(_root(preview_root) / "apps" / f"{app_id}.json")
    candidate = link.get("preview")
    if candidate and link.get("version") == version_id and live_available(preview_root / candidate):
        return candidate
    if compiled_id and (
        (preview_root / compiled_id / "web/index.html").is_file() or live_available(preview_root / compiled_id)
    ):
        return compiled_id
    return None


def use_compiled_preview(preview_root: Path, app_id: str, version_id: str) -> None:
    path = _root(preview_root) / "apps" / f"{app_id}.json"
    if _read_json(path).get("version") == version_id:
        path.unlink(missing_ok=True)


def safe_asset(asset: str) -> bool:
    # Expose the Flutter loader and application assets, never the debugger,
    # VM service, or Dart source endpoints.
    parts = asset.split("/")
    if "%" in asset or "\\" in asset or any(part in {"", ".", ".."} or part.startswith("$") for part in parts):
        return False
    if parts[0] in {"assets", "canvaskit", "icons"} and len(parts) > 1:
        return True
    return (
        not asset.startswith(("_", "."))
        and Path(asset).suffix in {".html", ".js", ".mjs", ".json", ".wasm", ".ico", ".png"}
        and ".dwds." not in asset
    )


class _UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def get_request(self):
        request, _ = super().get_request()
        return request, ("local", 0)


class _AssetHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *_):
        pass

    def do_GET(self):
        parsed = urlsplit(self.path)
        if not safe_asset(unquote(parsed.path).removeprefix("/")):
            self.send_error(404)
            return
        session = self.server.session
        session.touch()
        upstream = http.client.HTTPConnection("127.0.0.1", session.port, timeout=15)
        try:
            upstream.request("GET", self.path)
            response = upstream.getresponse()
            body = response.read()
            content_type = response.getheader("Content-Type", "application/octet-stream")
        except (OSError, http.client.HTTPException):
            self.send_error(502)
            return
        finally:
            upstream.close()
        if 300 <= response.status < 400:
            self.send_error(404)
            return
        self.send_response(response.status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


class Session:
    def __init__(self, preview_root: Path, app_id: str, revision: str):
        self.id = uuid4().hex
        self.app_id = app_id
        self.revision = revision
        self.root = _root(preview_root) / self.id
        self.project = self.root / "project"
        self.process = None
        self.server = None
        self.app = None
        self.port = 0
        self._events = queue.Queue()
        self._request_id = 0
        self._activity = time.monotonic()
        self._closed = threading.Event()

    @property
    def running(self) -> bool:
        return not self._closed.is_set() and self.process is not None and self.process.poll() is None

    def touch(self):
        self._activity = time.monotonic()

    def start(self):
        try:
            self.process = subprocess.Popen(
                [
                    "flutter", "run", "-d", "web-server", "--debug", "--machine", "--no-pub",
                    "--web-hostname=127.0.0.1", "--no-web-enable-expression-evaluation",
                    "--no-web-experimental-hot-reload", "--no-cross-origin-isolation",
                ],
                cwd=self.project, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", start_new_session=True,
            )
            threading.Thread(target=self._read_events, daemon=True).start()
            deadline = time.monotonic() + 75
            for event in self._messages(deadline):
                params = event.get("params", {})
                if event.get("event") == "app.webLaunchUrl":
                    url = urlsplit(params["url"])
                    if url.hostname == "127.0.0.1" and url.port:
                        self.port = url.port
                elif event.get("event") == "app.started":
                    self.app = params["appId"]
                    if self.port:
                        break
            self.server = _UnixServer(str(self.root / "web.sock"), _AssetHandler)
            self.server.session = self
            threading.Thread(target=self.server.serve_forever, daemon=True).start()
            threading.Thread(target=self._watch, daemon=True).start()
        except (OSError, ValueError, KeyError, LivePreviewUnavailable) as error:
            self.close()
            raise LivePreviewUnavailable("Flutter’s live preview could not start.") from error

    def _read_events(self):
        for line in self.process.stdout:
            if not line.startswith("["):
                continue
            try:
                events = json.loads(line)
            except ValueError:
                continue
            for event in events:
                if isinstance(event, dict):
                    self._events.put(event)
        self._events.put(None)

    def _messages(self, deadline):
        while self.running:
            try:
                event = self._events.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if event is None:
                break
            yield event
        raise LivePreviewUnavailable("Flutter’s live compiler stopped responding.")

    def restart(self):
        if not self.running:
            raise LivePreviewUnavailable("The live preview has stopped.")
        self.touch()
        self._request_id += 1
        command = [{
            "id": self._request_id, "method": "app.restart",
            "params": {"appId": self.app, "fullRestart": True},
        }]
        try:
            self.process.stdin.write(json.dumps(command) + "\n")
            self.process.stdin.flush()
        except OSError as error:
            raise LivePreviewUnavailable("Couldn’t contact the Flutter compiler.") from error
        for event in self._messages(time.monotonic() + 30):
            if event.get("id") != self._request_id:
                continue
            result = event.get("result")
            if not isinstance(result, dict):
                raise LivePreviewUnavailable("Flutter could not restart the live preview.")
            if result.get("code") != 0:
                raise LiveCompileError("Flutter rejected this change while restarting the browser preview.")
            return

    def _watch(self):
        while not self._closed.wait(5):
            if not self.running or time.monotonic() - self._activity > IDLE_SECONDS:
                self.close()
                return

    def close(self):
        if self._closed.is_set():
            return
        self._closed.set()
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        if self.process and self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait()
            except ProcessLookupError:
                pass
        shutil.rmtree(self.root, ignore_errors=True)


def start(preview_root: Path, app_id: str, revision: str, project: Path) -> Session:
    for key, existing in list(_sessions.items()):
        if not existing.running or key == app_id:
            existing.close()
            _sessions.pop(key)
    if len(_sessions) >= MAX_SESSIONS:
        raise LivePreviewUnavailable("The live preview worker is busy.")
    session = Session(preview_root, app_id, revision)
    try:
        session.root.mkdir(parents=True)
        project.rename(session.project)
        session.start()
    except OSError as error:
        session.close()
        raise LivePreviewUnavailable("Wally couldn’t prepare the live preview workspace.") from error
    _sessions[app_id] = session
    return session


def for_revision(app_id: str, version_id: str) -> Session | None:
    session = _sessions.get(app_id)
    if session and session.running and session.revision == version_id:
        return session
    return None


def restart_from(session: Session, project: Path) -> None:
    def dart_files(root: Path) -> dict[Path, bytes]:
        return {file.relative_to(root): file.read_bytes() for file in (root / "lib").rglob("*.dart")}

    try:
        if (session.project / "pubspec.lock").read_bytes() != (project / "pubspec.lock").read_bytes():
            raise LivePreviewUnavailable("This version has different Flutter dependencies.")
        old = dart_files(session.project)
        new = dart_files(project)
    except OSError as error:
        raise LivePreviewUnavailable("The live compiler’s workspace is unavailable.") from error
    changed = {path for path in old.keys() | new.keys() if old.get(path) != new.get(path)}

    def install(files: dict[Path, bytes]) -> None:
        for relative in changed:
            target = session.project / relative
            source = files.get(relative)
            if source is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source)

    try:
        install(new)
        session.restart()
    except LiveCompileError:
        try:
            install(old)
            session.restart()
        except (OSError, LiveCompileError, LivePreviewUnavailable):
            session.close()
        raise
    except (OSError, LivePreviewUnavailable) as error:
        session.close()
        raise LivePreviewUnavailable("Flutter’s live compiler could not be reused.") from error


def publish(preview: Path, session: Session, revision: str, manifest: Path) -> None:
    web = preview / "web"
    web.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(manifest, web / visual_preview.MANIFEST)
    _atomic_json(preview / META, {"session": session.id})
    _atomic_json(_root(preview.parent) / "apps" / f"{session.app_id}.json", {
        "preview": preview.name, "version": revision,
    })
    session.revision = revision


@worker_process_shutdown.connect
def _shutdown(**_):
    _worker_lease.set()
    for session in list(_sessions.values()):
        session.close()
    _sessions.clear()


atexit.register(_shutdown)
