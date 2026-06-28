import asyncio
import json
from datetime import datetime
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Awaitable, Callable

from celery import Task
from celery.exceptions import Retry

from app.build.template_manager import FLUTTER_TEMPLATE_DIR, TemplateManager
from app.database import SessionLocal
from app.llm.prompts import BUILD_REPAIR_SYSTEM_PROMPT
from app.llm.providers import get_provider
from app.config import settings
from app.models.app_models import Build, BuildStatus
from app.storage.providers import get_storage_provider
from app.tasks.celery_app import celery_app
from app.validation.validators import normalize_generated_dart, validate_dart_code
from app.websocket.manager import send_build_event

FLUTTER_BUILD_COMMAND = (
    "flutter pub get"
    " && flutter analyze --no-pub --no-fatal-infos --no-fatal-warnings lib"
    " && flutter build apk --release --no-pub"
)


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

    build.status = BuildStatus.BUILDING
    build.started_at = datetime.utcnow()
    self.db.commit()
    _fire_and_forget(
        lambda: send_build_event(
            {"type": "build_started", "build_id": build_id}, build.user_id
        )
    )

    project_dir = None
    retrying = False
    try:
        project_dir = _prepare_build_directory(build_id)
        result = _run_flutter_build(build_id, project_dir)
        if not result["success"]:
            repair_result = _attempt_ai_build_repair(
                build_id=build_id,
                project_dir=project_dir,
                app_code=build.app.generated_code,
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
            build.status = BuildStatus.SUCCESS
            build.apk_path = remote_key
            build.apk_size = result["apk_size"]
            build.completed_at = datetime.utcnow()
            self.db.commit()
            _fire_and_forget(
                lambda: _notify_build_complete(build_id, build.user_id)
            )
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
        _fire_and_forget(
            lambda: send_build_event(
                {"type": "build_failed", "build_id": build_id, "error": build.error_log},
                build.user_id,
            )
        )
    finally:
        if project_dir is not None and not retrying:
            shutil.rmtree(project_dir, ignore_errors=True)
        self.db.commit()

    return {"build_id": build_id, "status": build.status.value}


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
    if TemplateManager.update_staged_widget_wrapper(project_dir):
        _append_build_log(build_id, "Updated the staged Flutter widget wrapper.\n")
    if settings.BUILD_RUNNER == "local":
        command = ["sh", "-c", FLUTTER_BUILD_COMMAND]
        _append_build_log(build_id, "Starting APK build with the worker’s Flutter SDK.\n")
        result = _run_logged_command(build_id, command, cwd=project_dir, timeout=settings.BUILD_TIMEOUT)
        return _flutter_build_result(result, project_dir, result.stdout)

    """Run Flutter build in Docker container."""
    cmd = _docker_build_command(project_dir)
    _append_build_log(
        build_id,
        "Starting APK build with Docker...\n"
        f"Command: {' '.join(cmd)}\n",
    )
    result = _run_logged_command(build_id, cmd)
    combined_log = result.stdout
    if result.returncode != 0 and "permission denied" in result.stderr.lower():
        sudo_cmd = ["sudo", "-n", *cmd]
        _append_build_log(
            build_id,
            "\nDocker socket permission denied. Retrying with passwordless sudo...\n"
            f"Command: {' '.join(sudo_cmd)}\n",
        )
        result = _run_logged_command(build_id, sudo_cmd)
        combined_log += result.stdout
    if result.returncode != 0 and _local_flutter_available():
        local_cmd = ["sh", "-c", FLUTTER_BUILD_COMMAND]
        _append_build_log(
            build_id,
            "\nDocker build did not complete. Retrying with local Flutter...\n"
            f"Command: {' '.join(local_cmd)}\n",
        )
        result = _run_logged_command(build_id, local_cmd, cwd=project_dir)
        combined_log += result.stdout
    return _flutter_build_result(result, project_dir, combined_log)


def _flutter_build_result(result: subprocess.CompletedProcess, project_dir: str, log: str) -> dict:
    if result.returncode == 0:
        apk_path = f"{project_dir}/build/app/outputs/flutter-apk/app-release.apk"
        size = os.path.getsize(apk_path)
        return {"success": True, "apk_path": apk_path, "apk_size": size, "log": log}
    return {"success": False, "error": result.stderr, "log": log}


def _compiler_error_summary(output: str) -> str:
    diagnostics = [
        line.strip()
        for line in output.splitlines()
        if re.search(r"^\s*error\s+•|\.dart:\d+:\d+:\s*Error:", line)
    ]
    return "\n".join(dict.fromkeys(diagnostics)) if diagnostics else output


def _docker_build_command(project_dir: str) -> list[str]:
    return [
        "docker", "run", "--rm",
        "-v", f"{project_dir}:/workspace",
        "-w", "/workspace",
        "ghcr.io/cirruslabs/flutter:3.16.0",
        "sh", "-c",
        FLUTTER_BUILD_COMMAND,
    ]


def _attempt_ai_build_repair(
    build_id: str,
    project_dir: str,
    app_code: str,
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
    prompt = (
        "Flutter project file: lib/generated_app.dart\n\n"
        "Generated widget code:\n"
        f"{app_code[:12000]}\n\n"
        "Build output:\n"
        f"{build_output[-12000:]}\n\n"
        "Return the JSON repair plan now."
    )
    try:
        provider = get_provider(
            provider_name,
            api_key,
            temperature=0.1,
            max_tokens=min(settings.LLM_MAX_TOKENS, 8192),
        )
        raw = asyncio.run(provider.generate(prompt, BUILD_REPAIR_SYSTEM_PROMPT))
        plan = _parse_repair_plan(raw)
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
