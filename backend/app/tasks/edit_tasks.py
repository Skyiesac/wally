import asyncio
import logging
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from app.build.project_source import app_project_config, latest_app_version
from app.build.template_manager import FLUTTER_TEMPLATE_DIR, TemplateManager
from app.config import settings
from app.database import SessionLocal
from app.generation.orchestrator import GenerationOrchestrator
from app.generation.project_editor import (
    ProjectChange, ProjectEditError, apply_changes, project_inputs, propose_edit,
)
from app.models.app_models import App, AppEdit, AppVersion, generate_uuid
from app.tasks.build_tasks import (
    PREVIEW_ROOT, _compile_preview, _compiler_error_summary, _dart_compiler_diagnostics,
    _docker_build_command, _run_preview_command, stage_preview,
)
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)
WIDGET = "lib/generated_app.dart"
REPAIR_TIMEOUT = 120
REPAIR_TIMEOUT_MESSAGE = "The AI provider didn’t finish the Flutter repair in time. Try again or choose a different model."


def legacy_prompt(version: AppVersion) -> str | None:
    if version.version_number == 1 or (version.generation_metadata or {}).get("edit_id"):
        return None
    prompt = version.prompt
    if prompt.startswith("Modify this Flutter code:") and "\n\nUser request: " in prompt:
        prompt = prompt.rpartition("\n\nUser request: ")[2]
    return prompt[:2000]


def expire_edit(edit: AppEdit) -> None:
    if edit.status not in {"queued", "working"}:
        return
    now = datetime.utcnow()
    repair_deadline = edit.payload.get("repair_deadline")
    started = edit.started_at or edit.created_at
    seconds = settings.BUILD_TIMEOUT + 30 if edit.started_at else 600
    if repair_deadline and now > datetime.fromisoformat(repair_deadline):
        edit.status = "error"
        edit.message = REPAIR_TIMEOUT_MESSAGE
        edit.payload = {}
    elif now > started + timedelta(seconds=seconds):
        edit.status = "error"
        edit.message = "This request timed out. Try again."
        edit.payload = {}


def _command(project: Path, command: str) -> list[str]:
    if settings.BUILD_RUNNER == "local":
        return ["sh", "-c", command]
    return _docker_build_command(str(project), f"export PUB_CACHE=/workspace/.wally-pub-cache; {command}")


def _validate_and_render(project: Path, preview_id: str, android: bool) -> None:
    _run_preview_command(_command(project, "flutter pub get"), project)
    if android:
        _run_preview_command(
            _command(project, "flutter analyze --no-pub --no-fatal-infos --no-fatal-warnings lib"), project,
        )
        _run_preview_command(
            _command(project, "flutter build apk --release --no-pub"), project, timeout=settings.BUILD_TIMEOUT // 2,
        )
    widget = project / WIDGET
    if widget.is_file():
        (project / ".wally-source").write_bytes(widget.read_bytes())
    command = _command(project, "flutter build web --release --no-pub --no-web-resources-cdn --pwa-strategy=none")
    _compile_preview(command, project, settings.BUILD_RUNNER == "local" and widget.is_file(), preview_id)
    if not (project / "build/web/index.html").is_file():
        raise ProjectEditError("Flutter did not produce a preview.")


def _write_changes(project: Path, previous: dict, current: dict) -> dict[str, str | None]:
    delta = {path: current.get(path) for path in previous.keys() | current.keys()
             if previous.get(path) != current.get(path)}
    for name, content in delta.items():
        path = project / name
        if content is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
    return delta


def _progress(edit_id: str, message: str, *, repairing: bool = False) -> None:
    with SessionLocal.begin() as db:
        edit = db.scalar(select(AppEdit).where(AppEdit.id == edit_id).with_for_update())
        if edit:
            expire_edit(edit)
        working = edit is not None and edit.status == "working"
        if working:
            edit.message = message
            payload = dict(edit.payload)
            if repairing:
                payload["repair_deadline"] = (datetime.utcnow() + timedelta(seconds=REPAIR_TIMEOUT + 5)).isoformat()
            else:
                payload.pop("repair_deadline", None)
            edit.payload = payload
    if not working:
        raise ProjectEditError("This request is no longer active.")


def _plan(files: dict, history: list, prompt: str, provider: str, key: str, feedback: str = "", *, timeout: int = 300):
    async def request():
        return await asyncio.wait_for(propose_edit(files, history, prompt, provider, key, feedback), timeout=timeout)

    return asyncio.run(request())


@celery_app.task(ignore_result=True)
def edit_app_project(edit_id: str, provider: str | None = None, api_key: str | None = None) -> None:
    project = Path("/tmp/builds") / edit_id
    preview = PREVIEW_ROOT / edit_id
    published = False
    claimed = False
    try:
        with SessionLocal.begin() as db:
            job = db.scalar(select(AppEdit).where(AppEdit.id == edit_id).with_for_update())
            if job is None or job.status != "queued":
                return
            expire_edit(job)
            if job.status != "queued":
                return
            claimed = True
            app = db.get(App, job.app_id)
            base = db.get(AppVersion, job.base_version_id)
            target = db.get(AppVersion, job.payload["version_id"]) if job.action == "restore" else base
            if app is None or base is None or target is None:
                raise ProjectEditError("This project version is no longer available.")
            job.status = "working"
            job.started_at = datetime.utcnow()
            job.message = "Reviewing the existing project…" if job.action == "edit" else "Preparing Flutter…"
            action, prompt, payload = job.action, job.prompt, job.payload
            app_id, base_id = app.id, base.id
            config = app_project_config(db, app, "1.0.0", target)
            history = [{"request": app.original_prompt, "reply": "App created."}]
            if action == "edit":
                previous_versions = db.scalars(select(AppVersion).where(AppVersion.app_id == app_id)
                                               .order_by(AppVersion.version_number.desc()).limit(8)).all()
                prior = db.scalars(select(AppEdit).where(
                    AppEdit.app_id == app.id, AppEdit.id != edit_id, AppEdit.action != "preview",
                    AppEdit.status.in_(("success", "error")),
                ).order_by(AppEdit.created_at.desc()).limit(8)).all()
                turns = [(entry.created_at, entry.prompt, entry.message) for entry in prior]
                turns.extend((version.created_at, previous_prompt, "Version saved.")
                             for version in previous_versions if (previous_prompt := legacy_prompt(version)))
                history.extend({"request": text, "reply": message} for _, text, message in sorted(turns)[-8:])

        stage_preview(edit_id)
        TemplateManager(FLUTTER_TEMPLATE_DIR).prepare_project(config, str(project))
        original = project_inputs(project)
        files = original
        overrides = dict(config.project_files)
        reply = {"preview": "Preview ready.", "restore": "Restored the selected version.", "text": "Saved the text changes."}.get(action)
        if action == "edit":
            try:
                plan = _plan(files, history, prompt, provider, api_key)
            except ProjectEditError:
                raise
            except Exception as error:
                raise ProjectEditError(GenerationOrchestrator._provider_error_message(provider, error)) from error
            if not plan.changes:
                raise ProjectEditError(plan.summary or "Wally couldn’t find a change to apply.")
            files = apply_changes(files, plan.changes)
            reply = plan.summary or "Updated your app."
        elif action == "text":
            if WIDGET not in files:
                raise ProjectEditError("This version does not have an editable preview text file.")
            source = files[WIDGET]
            replacement = payload["source"]
            files = apply_changes(files, [ProjectChange(path=WIDGET, action="replace", before=source, after=replacement)])

        _write_changes(project, original, files)
        android = action != "preview"
        _progress(edit_id, "Checking Flutter for web and Android…" if android else "Preparing the browser preview…")
        try:
            _validate_and_render(project, edit_id, android)
        except subprocess.CalledProcessError as error:
            if action not in {"edit", "preview"} or not api_key:
                raise
            output = _compiler_error_summary(error.output or "")[:4500]
            logger.info("Project edit %s needs a Flutter repair: %s", edit_id, output[:1500])
            _progress(edit_id, "Asking the AI provider to repair a Flutter error…", repairing=True)
            try:
                plan = _plan(files, history, prompt, provider, api_key, output, timeout=REPAIR_TIMEOUT)
            except TimeoutError as repair_error:
                raise ProjectEditError(REPAIR_TIMEOUT_MESSAGE) from repair_error
            except ProjectEditError:
                raise
            except Exception as repair_error:
                detail = GenerationOrchestrator._provider_error_message(provider, repair_error)
                raise ProjectEditError(f"Flutter repair couldn’t finish. {detail}") from repair_error
            if not plan.changes:
                raise ProjectEditError(plan.summary or "Wally couldn’t repair the compilation error.") from error
            repaired = apply_changes(files, plan.changes)
            if repaired == files:
                raise ProjectEditError("Wally couldn’t repair the compilation error.") from error
            # The browser build may have instrumented the widget. Restore the
            # canonical source before applying a repair or rebuilding either target.
            for name, content in files.items():
                (project / name).write_text(content)
            (project / "lib/wally_preview_text.dart").unlink(missing_ok=True)
            (project / "web/wally-text-ranges.json").unlink(missing_ok=True)
            shutil.rmtree(project / "build/web", ignore_errors=True)
            _write_changes(project, files, repaired)
            files = repaired
            _progress(edit_id, "Checking the repaired Flutter project…")
            _validate_and_render(project, edit_id, action != "preview" or bool(plan.changes))

        delta = {path: files.get(path) for path in original.keys() | files.keys()
                 if original.get(path) != files.get(path)}
        # Pin the validated Flutter inputs to this revision, including files
        # the edit did not touch. Keep prior deletions when restoring a revision.
        overrides.update({path: files.get(path) for path in original.keys() | files.keys()})
        lock = project / "pubspec.lock"
        if lock.is_file():
            overrides["pubspec.lock"] = lock.read_text()

        (project / "build/web").rename(preview / "web")
        with SessionLocal.begin() as db:
            locked_app = db.scalar(select(App).where(App.id == app_id).with_for_update())
            job = db.get(AppEdit, edit_id)
            if job:
                expire_edit(job)
            latest = latest_app_version(db, app_id)
            if job is None or job.status != "working":
                return
            if locked_app is None or latest is None or latest.id != base_id:
                raise ProjectEditError("Another change was saved first. Review the latest version and try again.")
            metadata = {**(latest.generation_metadata or {}), "project_files": overrides, "preview_id": edit_id}
            if action == "preview" and not delta:
                latest.generation_metadata = metadata
            else:
                metadata["edit_id"] = edit_id
                db.add(AppVersion(
                    id=generate_uuid(), app_id=app_id, version_number=latest.version_number + 1,
                    prompt=prompt[:2000], generated_code=config.generated_code, generation_metadata=metadata,
                ))
                locked_app.generated_code = config.generated_code
                locked_app.updated_at = datetime.utcnow()
            job.status = "success"
            job.message = reply
            job.payload = {}
        published = True
    except Exception as error:
        if isinstance(error, ProjectEditError):
            message = str(error)
        elif isinstance(error, subprocess.TimeoutExpired):
            message = "Flutter took too long to check this change. Try a smaller request."
        elif isinstance(error, subprocess.CalledProcessError):
            logger.warning("Project edit %s failed Flutter validation: %s", edit_id, (error.output or "")[-2000:])
            diagnostics = _dart_compiler_diagnostics(error.output or "")
            detail = next((line for line in diagnostics if "lib/" in line), "")
            message = f"Flutter couldn’t compile this version. {detail[:300] or 'Try rephrasing the change.'}"
        else:
            logger.exception("Project edit %s failed", edit_id)
            message = "Wally couldn’t complete this request. Try again."
        with SessionLocal.begin() as db:
            job = db.get(AppEdit, edit_id)
            if job and job.status in {"working", "queued"}:
                job.status = "error"
                job.message = message
                job.payload = {}
    finally:
        if claimed:
            shutil.rmtree(project, ignore_errors=True)
        if claimed and not published:
            shutil.rmtree(preview, ignore_errors=True)
