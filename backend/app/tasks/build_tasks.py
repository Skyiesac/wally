import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Awaitable, Callable

from celery import Task
from celery.exceptions import Retry

from app.build.project_source import project_source_key, read_project_source
from app.build import visual_preview
from app.build.template_manager import FLUTTER_TEMPLATE_DIR, GENERATED_WRAPPER, TemplateManager
from app.database import SessionLocal
from app.llm.prompts import BUILD_REPAIR_SYSTEM_PROMPT
from app.llm.providers import get_provider
from app.config import settings
from app.models.app_models import Build, BuildStatus, ProjectAccess
from app.storage.providers import get_storage_provider
from app.tasks.celery_app import celery_app
from app.validation.validators import normalize_generated_dart, validate_dart_code
from app.websocket.manager import send_build_event

FLUTTER_BUILD_COMMAND = (
    "flutter pub get"
    " && flutter analyze --no-pub --no-fatal-infos --no-fatal-warnings lib"
    " && flutter build apk --release --no-pub"
)
FLUTTER_WEB_PREVIEW_COMMAND = "flutter build web --debug --no-pub --no-web-resources-cdn --pwa-strategy=none"
PREVIEW_ROOT = Path("/tmp/builds/.previews")
PREVIEW_TIMEOUT = 180
PREVIEW_TTL = 3600
logger = logging.getLogger(__name__)


class DatabaseTask(Task):
    _db = None

    @property
    def db(self):
        if self._db is None:
            self._db = SessionLocal()
        return self._db

    def after_return(self, *args, **kwargs):
        if self._db is not None:
            self._db.close()
            self._db = None


class FlutterBuildError(RuntimeError):
    pass


@celery_app.task(bind=True, base=DatabaseTask, max_retries=settings.MAX_BUILD_RETRIES)
def build_apk(self, build_id: str, ai_provider: str | None = None, ai_api_key: str | None = None) -> dict:
    """Compile and publish the APK for a saved build."""
    build = self.db.query(Build).filter(Build.id == build_id).with_for_update().first()
    if build is None:
        raise ValueError(f"Build not found: {build_id}")
    if build.status not in (BuildStatus.PENDING, BuildStatus.QUEUED):
        status = build.status.value
        self.db.commit()
        return {"build_id": build_id, "status": status}

    # This legacy socket takes an unauthenticated user ID. Private build
    # artifacts use the existing authenticated workspace and build polling.
    broadcast = self.db.get(ProjectAccess, build.app_id) is None
    build.status = BuildStatus.BUILDING
    build.started_at = datetime.utcnow()
    self.db.commit()
    if broadcast:
        _fire_and_forget(lambda: send_build_event({"type": "build_started", "build_id": build_id}, build.user_id))

    project_dir = None
    retrying = False
    preview_owns_project = False
    try:
        project_dir = _prepare_build_directory(build_id)
        result = _run_flutter_build(build_id, project_dir)
        if not result["success"] and not (Path(project_dir) / ".wally-versioned-project").is_file():
            repair_result = _attempt_ai_build_repair(
                build_id=build_id,
                project_dir=project_dir,
                build_output=f"{result.get('log', '')}\n{result.get('error', '')}",
                ai_provider=ai_provider,
                ai_api_key=ai_api_key,
            )
            if repair_result is not None:
                result = repair_result
        if result["success"]:
            storage = get_storage_provider()
            remote_key = f"builds/{build_id}/app-release.apk"
            _run_async(lambda: storage.upload_file(result["apk_path"], remote_key))
            try:
                project_source = read_project_source(project_dir, result["apk_path"])
                with TemporaryDirectory(prefix="wally-build-source-") as directory:
                    snapshot = Path(directory) / "project-source.json"
                    snapshot.write_text(project_source.model_dump_json(exclude_none=True))
                    _run_async(lambda: storage.upload_file(str(snapshot), project_source_key(build_id)))
            except Exception:
                logger.exception("Could not save project source for APK %s", build_id)
            build.status = BuildStatus.SUCCESS
            build.apk_path = remote_key
            build.apk_size = result["apk_size"]
            build.completed_at = datetime.utcnow()
            preview_staged = False
            try:
                stage_preview(build_id)
                preview_staged = True
            except OSError:
                logger.exception("Could not stage Flutter preview for build %s", build_id)
            self.db.commit()
            if broadcast:
                _fire_and_forget(lambda: _notify_build_complete(build_id, build.user_id))
            if preview_staged:
                preview_owns_project = _queue_build_preview(build_id, result["runner"])
        else:
            raise FlutterBuildError(_compiler_error_summary(result["error"]))
    except Exception as e:
        self.db.refresh(build, attribute_names=["error_log"])
        if isinstance(e, FlutterBuildError):
            build.error_log = f"{e}\n\n{build.error_log or ''}".rstrip()
        else:
            build.error_log = f"{build.error_log or ''}{e}\n"
        if (
            not isinstance(e, FlutterBuildError)
            and not self.request.called_directly
            and self.request.retries < self.max_retries
        ):
            build.status = BuildStatus.QUEUED
            self.db.commit()
            try:
                self.retry(exc=e, countdown=60)
            except Retry:
                retrying = True
                raise
            except Exception as retry_error:
                build.error_log += f"Could not retry the build ({type(retry_error).__name__}).\n"
        build.status = BuildStatus.FAILED
        build.completed_at = datetime.utcnow()
        self.db.commit()
        if broadcast:
            _fire_and_forget(lambda: send_build_event(
                {"type": "build_failed", "build_id": build_id, "error": build.error_log}, build.user_id,
            ))
    finally:
        if project_dir is not None and not retrying and not preview_owns_project:
            shutil.rmtree(project_dir, ignore_errors=True)
        self.db.commit()

    if preview_owns_project and not settings.use_build_worker:
        render_preview.run(build_id, build_runner=result["runner"])

    return {"build_id": build_id, "status": build.status.value}


def stage_preview(preview_id: str) -> None:
    preview = PREVIEW_ROOT / preview_id
    PREVIEW_ROOT.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - PREVIEW_TTL
    for entry in PREVIEW_ROOT.iterdir():
        if entry == preview:
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except FileNotFoundError:
            pass
    for entry in (PREVIEW_ROOT.parent / visual_preview.EDITOR_MAP_DIR).glob("*.json"):
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
    preview.mkdir(exist_ok=True)


def _queue_build_preview(build_id: str, runner: str) -> bool:
    """Transfer the compiled project's directory to the preview task."""
    try:
        if settings.use_build_worker:
            render_preview.apply_async(args=(build_id,), kwargs={"build_runner": runner}, retry=False)
        return True
    except Exception:
        shutil.rmtree(PREVIEW_ROOT / build_id, ignore_errors=True)
        logger.exception("Could not queue Flutter preview for build %s", build_id)
        return False


@celery_app.task
def render_preview(
    preview_id: str,
    build_runner: str | None = None,
    ai_provider: str | None = None,
    ai_api_key: str | None = None,
) -> None:
    """Compile the staged Flutter app for the browser and publish it atomically."""
    project = Path("/tmp/builds") / preview_id
    preview = PREVIEW_ROOT / preview_id
    if (preview / "web" / "index.html").is_file():
        return
    failure = "service"
    try:
        if not preview.is_dir():
            return
        (preview / "rendering").touch()
        # A final preview uses the package config and lockfile from the APK build.
        # The draft project resolves its own dependencies before compiling.
        runner = build_runner or settings.BUILD_RUNNER
        command = FLUTTER_WEB_PREVIEW_COMMAND
        if runner == "local":
            command += " --no-wasm-dry-run"
        draft = build_runner is None
        source_path = project / ".wally-source"
        submitted_source = source_path.read_text() if draft else None
        reviewed_source = (
            normalize_generated_dart(submitted_source) if submitted_source is not None else None
        )
        if reviewed_source != submitted_source:
            source_path.write_text(reviewed_source)
        if runner == "local":
            if draft:
                _run_preview_command(["flutter", "pub", "get"], project)
            cmd = ["sh", "-c", command]
        else:
            prefix = ["sudo", "-n"] if runner == "sudo-docker" else []
            if draft:
                _run_preview_command([*prefix, *_docker_build_command(str(project), "flutter pub get")], project)
            cmd = [*prefix, *_docker_build_command(str(project), command)]
        try:
            _compile_preview(cmd, project, draft and runner == "local", preview_id)
        except subprocess.CalledProcessError as error:
            diagnostics = _dart_compiler_diagnostics(error.output or "")
            if not draft or reviewed_source is None or not any(
                "lib/generated_app.dart:" in line for line in diagnostics
            ):
                raise
            failure = "code"
            (preview / "repairing").touch()
            repaired_source = _repair_preview_source(
                reviewed_source, "\n".join(diagnostics), ai_provider, ai_api_key,
            )
            if repaired_source is None:
                raise
            reviewed_source, component_name = repaired_source
            TemplateManager(FLUTTER_TEMPLATE_DIR).write_generated_widget(
                str(project), reviewed_source, component_name,
            )
            source_path.write_text(reviewed_source)
            shutil.rmtree(project / "build" / "web", ignore_errors=True)
            _compile_preview(cmd, project, runner == "local", preview_id)
        web = project / "build" / "web"
        if not (web / "index.html").is_file():
            raise FileNotFoundError("Flutter did not produce a web entry point")
        if reviewed_source is not None and reviewed_source != submitted_source:
            (preview / "reviewed.dart").write_text(reviewed_source)
        web.rename(preview / "web")
    except Exception as error:
        logger.warning("Flutter preview %s failed: %s", preview_id, error)
        if isinstance(error, subprocess.CalledProcessError) and error.output:
            logger.warning("Flutter preview compiler output:\n%s", _compiler_error_summary(error.output)[:2500])
        if isinstance(error, subprocess.TimeoutExpired):
            failure = "timeout"
        (preview / "failure").write_text(failure)
    finally:
        shutil.rmtree(project, ignore_errors=True)


def _compile_preview(cmd: list[str], project: Path, editable: bool, preview_id: str, *, visual: bool = False) -> None:
    if visual:
        originals = visual_preview.instrument(project)
        try:
            _run_preview_command(cmd, project)
        except subprocess.CalledProcessError:
            if not originals:
                raise
            logger.warning("Retrying Flutter preview %s without visual instrumentation", preview_id)
            visual_preview.restore(project, originals, keep_manifest=False)
            shutil.rmtree(project / "build" / "web", ignore_errors=True)
            _run_preview_command(cmd, project)
        finally:
            visual_preview.restore(project, originals, keep_manifest=True)
        return

    original = _instrument_preview_text(project) if editable else None
    try:
        _run_preview_command(cmd, project)
    except subprocess.CalledProcessError:
        if original is None:
            raise
        logger.warning("Retrying Flutter preview %s without text editing", preview_id)
        (project / "lib" / "generated_app.dart").write_bytes(original)
        (project / "lib" / "wally_preview_text.dart").unlink()
        (project / "web" / "wally-text-ranges.json").unlink()
        shutil.rmtree(project / "build" / "web", ignore_errors=True)
        _run_preview_command(cmd, project)


def _repair_preview_source(
    source: str, diagnostics: str, ai_provider: str | None, ai_api_key: str | None,
) -> tuple[str, str] | None:
    provider_name = ai_provider or settings.DEFAULT_LLM_PROVIDER
    api_key = ai_api_key or _api_key_for_provider(provider_name)
    if not api_key:
        return None
    prompt = (
        f"Generated widget code:\n{source}\n\n"
        f"Flutter Web compiler errors:\n{diagnostics[:4500]}\n\n"
        "Return a replacement widget that fixes the compiler errors and preserves the app's "
        "functionality and design. Return give_up if a code-only fix is not possible."
    )
    try:
        plan = _request_build_repair(provider_name, api_key, prompt, timeout=60)
        if plan["action"] == "replace_generated_code":
            code = normalize_generated_dart(plan["generated_code"])
            validation = validate_dart_code(code)
            if code != source and validation.is_valid and validation.component_name:
                return code, validation.component_name
    except Exception as error:
        logger.warning("Flutter preview repair request failed (%s)", type(error).__name__)
    return None


def _run_preview_command(cmd: list[str], project: Path, timeout: int = PREVIEW_TIMEOUT) -> None:
    subprocess.run(
        cmd, cwd=project, check=True, timeout=timeout,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )


def _instrument_preview_text(project: Path) -> bytes | None:
    if not (project / ".wally-source").is_file():
        return None
    flutter = shutil.which("flutter")
    if flutter is None:
        return None
    sdk = Path(flutter).resolve().parent.parent
    package_config = sdk / "packages/flutter_tools/.dart_tool/package_config.json"
    if not package_config.is_file():
        return None
    scripts = Path(FLUTTER_TEMPLATE_DIR).parent.parent
    try:
        _run_preview_command(
            [
                str(sdk / "bin/dart"), f"--packages={package_config}",
                str(scripts / "instrument_preview_text.dart"), str(project), str(sdk),
            ],
            project,
            timeout=90,
        )
        instrumented = project / ".wally-instrumented"
        if not instrumented.is_file():
            return None
        generated = project / "lib" / "generated_app.dart"
        original = generated.read_bytes()
        shutil.copyfile(scripts / "wally_preview_text.dart", project / "lib/wally_preview_text.dart")
        (project / ".wally-text-ranges").rename(project / "web/wally-text-ranges.json")
        instrumented.replace(generated)
        return original
    except (OSError, subprocess.SubprocessError) as error:
        (project / "web/wally-text-ranges.json").unlink(missing_ok=True)
        logger.warning("Could not map Flutter preview text: %s", getattr(error, "output", None) or error)
        return None


def _run_async(coro_factory: Callable[[], Awaitable[None]]) -> None:
    """Run a coroutine to completion from sync context.

    Uses asyncio.run when no loop is running (default prefork pool); otherwise
    executes it on a dedicated thread with its own loop (solo pool, in-loop calls).
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(coro_factory())
        return
    result: dict[str, Exception] = {}

    def worker() -> None:
        try:
            asyncio.run(coro_factory())
        except Exception as e:
            result["exc"] = e

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join()
    if "exc" in result:
        raise result["exc"]


def _fire_and_forget(coro_factory: Callable[[], Awaitable[None]]) -> None:
    """Dispatch a notification without blocking the task.

    Uses asyncio.create_task when a loop is running (solo pool, in-loop calls),
    and asyncio.run when there is none (default prefork pool).
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _run_async(coro_factory)
    else:
        loop.create_task(coro_factory())


async def _notify_build_complete(build_id: str, user_id: str) -> None:
    download_url = f"/api/builds/{build_id}/download"
    await send_build_event(
        {"type": "build_complete", "build_id": build_id, "download_url": download_url},
        user_id,
    )


def _prepare_build_directory(build_id: str) -> str:
    """Prepare project directory for build."""
    project_dir = f"/tmp/builds/{build_id}"
    os.makedirs(project_dir, exist_ok=True)
    return project_dir


def _run_flutter_build(build_id: str, project_dir: str) -> dict:
    versioned = (Path(project_dir) / ".wally-versioned-project").is_file()
    if not versioned and TemplateManager.update_staged_widget_wrapper(project_dir):
        _append_build_log(build_id, "Updated the staged Flutter widget wrapper.\n")
    build_command = FLUTTER_BUILD_COMMAND
    if versioned and (Path(project_dir) / "pubspec.lock").is_file():
        build_command = build_command.replace("flutter pub get", "flutter pub get --enforce-lockfile", 1)
    if settings.BUILD_RUNNER == "local":
        command = ["sh", "-c", build_command]
        _append_build_log(build_id, "Starting APK build with the worker’s Flutter SDK.\n")
        result = _run_logged_command(build_id, command, cwd=project_dir, timeout=settings.BUILD_TIMEOUT)
        return _flutter_build_result(result, project_dir, result.stdout, "local")

    """Run Flutter build in Docker container."""
    cmd = _docker_build_command(project_dir, build_command)
    _append_build_log(
        build_id,
        "Starting APK build with Docker...\n"
        f"Command: {' '.join(cmd)}\n",
    )
    result = _run_logged_command(build_id, cmd)
    runner = "docker"
    combined_log = result.stdout
    if result.returncode != 0 and "permission denied" in result.stderr.lower():
        sudo_cmd = ["sudo", "-n", *cmd]
        _append_build_log(
            build_id,
            "\nDocker socket permission denied. Retrying with passwordless sudo...\n"
            f"Command: {' '.join(sudo_cmd)}\n",
        )
        result = _run_logged_command(build_id, sudo_cmd)
        runner = "sudo-docker"
        combined_log += result.stdout
    if result.returncode != 0 and _local_flutter_available():
        local_cmd = ["sh", "-c", build_command]
        _append_build_log(
            build_id,
            "\nDocker build did not complete. Retrying with local Flutter...\n"
            f"Command: {' '.join(local_cmd)}\n",
        )
        result = _run_logged_command(build_id, local_cmd, cwd=project_dir)
        runner = "local"
        combined_log += result.stdout
    return _flutter_build_result(result, project_dir, combined_log, runner)


def _flutter_build_result(result: subprocess.CompletedProcess, project_dir: str, log: str, runner: str) -> dict:
    if result.returncode == 0:
        apk_path = f"{project_dir}/build/app/outputs/flutter-apk/app-release.apk"
        size = os.path.getsize(apk_path)
        return {"success": True, "apk_path": apk_path, "apk_size": size, "log": log, "runner": runner}
    return {"success": False, "error": result.stderr, "log": log}


def _dart_compiler_diagnostics(output: str) -> list[str]:
    return list(dict.fromkeys(match.group().replace("\n", " ").strip() for match in re.finditer(
        r"^[ \t]*(?:error[ \t]+•[^\n]+|[^\n]+\.dart:\d+:\d+:[ \t]*(?:\n[ \t]*)?Error:[^\n]*)",
        output,
        re.MULTILINE,
    )))


def _compiler_error_summary(output: str) -> str:
    return "\n".join(_dart_compiler_diagnostics(output)) or output


def _docker_build_command(project_dir: str, command: str = FLUTTER_BUILD_COMMAND) -> list[str]:
    return [
        "docker", "run", "--rm",
        "-v", f"{project_dir}:/workspace",
        "-w", "/workspace",
        "ghcr.io/cirruslabs/flutter:3.16.0",
        "sh", "-c",
        command,
    ]


def _attempt_ai_build_repair(
    build_id: str,
    project_dir: str,
    build_output: str,
    ai_provider: str | None,
    ai_api_key: str | None,
) -> dict | None:
    provider_name = ai_provider or settings.DEFAULT_LLM_PROVIDER
    api_key = ai_api_key or _api_key_for_provider(provider_name)
    if not api_key:
        _append_build_log(
            build_id,
            "\nAI repair skipped: no API key available for build repair.\n",
            error=True,
        )
        return None

    _append_build_log(build_id, "\nBuild failed. Asking AI for one focused repair...\n")
    staged_source = (Path(project_dir) / "lib" / "generated_app.dart").read_text()
    app_code = staged_source.rpartition(GENERATED_WRAPPER)[0] or staged_source
    prompt = (
        "Flutter project file: lib/generated_app.dart\n\n"
        "Generated widget code:\n"
        f"{app_code[:12000]}\n\n"
        "Build output:\n"
        f"{build_output[-12000:]}\n\n"
        "Return the JSON repair plan now."
    )
    try:
        plan = _request_build_repair(provider_name, api_key, prompt)
        _append_build_log(build_id, f"AI repair reason: {plan.get('reason', 'No reason provided')}\n")
        if plan["action"] == "replace_generated_code":
            return _apply_ai_code_repair(build_id, project_dir, plan["generated_code"])
        if plan["action"] == "run_commands":
            return _run_ai_commands(build_id, project_dir, plan["commands"])
        _append_build_log(build_id, "AI repair gave up: no narrow safe fix found.\n", error=True)
    except Exception as e:
        provider_error = e.__cause__ if type(e) is ValueError and e.__cause__ else e
        status = getattr(provider_error, "status_code", None) or getattr(provider_error, "code", None)
        detail = f"HTTP {status}" if isinstance(status, int) else type(e).__name__
        _append_build_log(build_id, f"AI repair failed ({detail}).\n", error=True)
    return None


def _request_build_repair(
    provider_name: str, api_key: str, prompt: str, timeout: int | None = None,
) -> dict:
    async def generate() -> str:
        provider = get_provider(
            provider_name,
            api_key,
            temperature=0.1,
            max_tokens=min(settings.LLM_MAX_TOKENS, 8192),
        )
        return await asyncio.wait_for(provider.generate(prompt, BUILD_REPAIR_SYSTEM_PROMPT), timeout)

    return _parse_repair_plan(asyncio.run(generate()))


def _api_key_for_provider(provider_name: str) -> str | None:
    if provider_name == "openai":
        return settings.OPENAI_API_KEY
    if provider_name == "anthropic":
        return settings.ANTHROPIC_API_KEY
    if provider_name == "gemini":
        return settings.GEMINI_API_KEY
    return None


def _parse_repair_plan(raw: str) -> dict:
    fence_match = re.search(r"```(?:json)?\s*(.*?)```", raw, re.DOTALL)
    if fence_match:
        raw = fence_match.group(1)
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("AI repair response did not contain JSON")
    plan = json.loads(raw[start : end + 1])
    if not isinstance(plan, dict):
        raise ValueError("AI repair plan must be an object")
    action = plan.get("action")
    if action not in {"replace_generated_code", "run_commands", "give_up"}:
        raise ValueError(f"Unsupported AI repair action: {action}")
    return {
        "reason": str(plan.get("reason") or "")[:500],
        "action": action,
        "generated_code": str(plan.get("generated_code") or ""),
        "commands": plan.get("commands") if isinstance(plan.get("commands"), list) else [],
    }


def _apply_ai_code_repair(build_id: str, project_dir: str, generated_code: str) -> dict | None:
    generated_code = normalize_generated_dart(generated_code)
    validation = validate_dart_code(generated_code)
    if not validation.is_valid or validation.component_name is None:
        _append_build_log(
            build_id,
            f"AI repair rejected: replacement widget failed validation: {validation.errors}\n",
            error=True,
        )
        return None
    TemplateManager(FLUTTER_TEMPLATE_DIR).write_generated_widget(
        project_dir, generated_code, validation.component_name,
    )
    _append_build_log(build_id, "Applied AI replacement widget. Rebuilding once...\n")
    return _run_flutter_build(build_id, project_dir)


def _run_ai_commands(build_id: str, project_dir: str, commands: list) -> dict | None:
    combined_log = ""
    for command in commands[:4]:
        if not _is_allowed_ai_command(command):
            _append_build_log(build_id, f"AI command rejected: {command}\n", error=True)
            return None
        _append_build_log(build_id, f"Running AI repair command: {' '.join(command)}\n")
        result = _run_logged_command(build_id, command, cwd=project_dir)
        combined_log += result.stdout
        if result.returncode != 0:
            return {"success": False, "error": result.stderr, "log": combined_log}
    return _run_flutter_build(build_id, project_dir)


def _is_allowed_ai_command(command: object) -> bool:
    allowed = {
        ("flutter", "clean"),
        ("flutter", "pub", "get"),
        ("flutter", "build", "apk", "--release"),
        ("dart", "format", "lib/generated_app.dart"),
    }
    return isinstance(command, list) and tuple(command) in allowed


def _local_flutter_available() -> bool:
    return shutil.which("flutter") is not None


def _run_logged_command(
    build_id: str,
    cmd: list[str],
    cwd: str | None = None,
    timeout: int = 900,
) -> subprocess.CompletedProcess:
    output: list[str] = []
    process = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    start = time.monotonic()
    assert process.stdout is not None
    while True:
        line = process.stdout.readline()
        if line:
            output.append(line)
            _append_build_log(build_id, line)
        if process.poll() is not None:
            remaining = process.stdout.read()
            if remaining:
                output.append(remaining)
                _append_build_log(build_id, remaining)
            break
        if time.monotonic() - start > timeout:
            process.kill()
            message = f"\nBuild command timed out after {timeout} seconds.\n"
            output.append(message)
            _append_build_log(build_id, message, error=True)
            return subprocess.CompletedProcess(cmd, 124, "".join(output), message)
    text = "".join(output)
    return subprocess.CompletedProcess(cmd, process.returncode or 0, text, text)


def _append_build_log(build_id: str, text: str, error: bool = False) -> None:
    print(text, end="", flush=True)
    db = SessionLocal()
    try:
        build = db.query(Build).filter(Build.id == build_id).first()
        if build is None:
            return
        if error:
            build.error_log = f"{build.error_log or ''}{text}"
        else:
            build.build_log = f"{build.build_log or ''}{text}"
        db.commit()
    finally:
        db.close()
