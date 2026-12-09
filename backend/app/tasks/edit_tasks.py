import asyncio
import logging
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from app.build import live_preview, visual_preview
from app.build.project_assets import (
    MEDIA_TYPES, asset_blobs, asset_pubspec, describe_asset, discard_unreferenced_blob, referenced_assets, write_assets,
)
from app.build.project_source import app_project_config, latest_app_version
from app.build.style_theme import THEME_PATH, attach_default_theme, has_style_theme, render_theme
from app.build.template_manager import FLUTTER_TEMPLATE_DIR, TemplateManager
from app.config import settings
from app.database import SessionLocal
from app.generation.orchestrator import GenerationOrchestrator
from app.generation.project_editor import (
    ProjectChange, ProjectEditError, apply_changes, project_inputs, propose_edit,
)
from app.generation.requirements import ProjectRequirements, RequirementAnswer
from app.generation.styles import StyleId
from app.generation.widget_context import simple_widget_edit, widget_context
from app.models.app_models import App, AppEdit, AppVersion, ProjectAsset, generate_uuid
from app.tasks.build_tasks import (
    FLUTTER_WEB_PREVIEW_COMMAND, PREVIEW_ROOT, _compile_preview, _compiler_error_summary, _dart_compiler_diagnostics,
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


def _validate_and_render(
    project: Path, preview_id: str, *, action: str, dependencies_ready: bool = False,
) -> None:
    if not dependencies_ready:
        _run_preview_command(_command(project, "flutter pub get"), project)
    if action != "preview":
        _run_preview_command(
            _command(project, "flutter analyze --no-pub --no-fatal-infos --no-fatal-warnings lib"), project,
        )
    local = settings.BUILD_RUNNER == "local"
    web_command = FLUTTER_WEB_PREVIEW_COMMAND
    if local:
        web_command += " --no-wasm-dry-run"
    _compile_preview(_command(project, web_command), project, False, preview_id, visual=local)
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


def _plan(files: dict, history: list, prompt: str, provider: str, key: str, feedback: str = "", *,
          timeout: int = 300, requirements: dict | None = None, **context):
    async def request():
        return await asyncio.wait_for(
            propose_edit(files, history, prompt, provider, key, feedback, requirements=requirements, **context), timeout=timeout,
        )

    return asyncio.run(request())


def _answer_edit(app_id: str, base_id: str, edit_id: str, answer: str) -> None:
    with SessionLocal.begin() as db:
        db.scalar(select(App).where(App.id == app_id).with_for_update())
        job = db.scalar(select(AppEdit).where(AppEdit.id == edit_id).with_for_update())
        if job:
            expire_edit(job)
        if job is None or job.status != "working":
            return
        latest = latest_app_version(db, app_id)
        if latest is None or latest.id != base_id:
            raise ProjectEditError("Another change was saved first. Review the latest version and try again.")
        job.status = "success"
        job.message = answer
        job.payload = {}


def _prepare_assets(project: Path, files: dict, available: dict, blobs: dict) -> tuple[dict, dict]:
    try:
        required = referenced_assets(files, available)
        pubspec = asset_pubspec(files["pubspec.yaml"], required)
        if available:
            write_assets(project, required, blobs)
        return required, {**files, "pubspec.yaml": pubspec}
    except ValueError as error:
        raise ProjectEditError(str(error)) from error


def _apply_style(files: dict[str, str], style_id: StyleId) -> dict[str, str]:
    return {
        **files,
        THEME_PATH: render_theme(style_id),
        "lib/main.dart": attach_default_theme(files["lib/main.dart"]),
    }


@celery_app.task(ignore_result=True)
def edit_app_project(edit_id: str, provider: str | None = None, api_key: str | None = None) -> None:
    project = Path("/tmp/builds") / edit_id
    preview = PREVIEW_ROOT / edit_id
    published = False
    claimed = False
    live_session = None
    replacement_asset = None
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
            target = db.get(AppVersion, job.payload["version_id"]) if job.action in {"restore", "undo", "redo"} else base
            if app is None or base is None or target is None:
                raise ProjectEditError("This project version is no longer available.")
            job.status = "working"
            job.started_at = datetime.utcnow()
            job.message = "Reviewing the existing project…" if job.action == "edit" else "Preparing Flutter…"
            action, prompt, payload = job.action, job.prompt, job.payload
            app_id, base_id = app.id, base.id
            base_assets = (base.generation_metadata or {}).get("assets", {})
            config = app_project_config(db, app, "1.0.0", target)
            available_assets = {**config.project_assets, **payload.get("assets", {})}
            if action == "code":
                rows = db.scalars(select(ProjectAsset).where(ProjectAsset.app_id == app_id, ~ProjectAsset.deleted))
                for row in rows:
                    asset = describe_asset(row)
                    if row.id not in available_assets and (asset["path"] in payload["source"] or
                            asset["family"] and asset["family"] in payload["source"]):
                        available_assets[row.id] = asset
            if action == "asset_replace":
                replacement_asset = payload["asset"]
                available_assets[replacement_asset["id"]] = replacement_asset
            blobs = {**config.asset_blobs, **asset_blobs(
                db, app_id, {id_: asset for id_, asset in available_assets.items() if asset["blob_id"] not in config.asset_blobs},
            )}
            requirements = ProjectRequirements.model_validate((target.generation_metadata or {}).get("requirements", {}))
            history = [{"request": app.original_prompt, "reply": "App created."}]
            if action == "edit":
                previous_versions = db.scalars(select(AppVersion).where(AppVersion.app_id == app_id)
                                               .order_by(AppVersion.version_number.desc()).limit(8)).all()
                prior = db.scalars(select(AppEdit).where(
                    AppEdit.app_id == app.id, AppEdit.id != edit_id, AppEdit.action.notin_(("preview", "map", "live")),
                    AppEdit.status.in_(("success", "error")),
                ).order_by(AppEdit.created_at.desc()).limit(8)).all()
                turns = [(entry.created_at, entry.prompt, entry.message) for entry in prior]
                turns.extend((version.created_at, previous_prompt, "Version saved.")
                             for version in previous_versions if (previous_prompt := legacy_prompt(version)))
                history.extend({"request": text, "reply": message} for _, text, message in sorted(turns)[-8:])

        if action not in {"map", "edit"}:
            stage_preview(edit_id)
        TemplateManager(FLUTTER_TEMPLATE_DIR).prepare_project(config, str(project))
        if action == "live":
            if settings.BUILD_RUNNER != "local":
                raise live_preview.LivePreviewUnavailable("This worker cannot run a live Flutter preview.")
            _progress(edit_id, "Starting the live Flutter preview…")
            _run_preview_command(_command(project, "flutter pub get"), project)
            if not visual_preview.instrument(project):
                raise live_preview.LivePreviewUnavailable("Wally couldn’t map this project for live editing.")
            live_session = live_preview.start(PREVIEW_ROOT, app_id, base_id, project)
            with SessionLocal.begin() as db:
                db.scalar(select(App).where(App.id == app_id).with_for_update())
                job = db.get(AppEdit, edit_id)
                latest = latest_app_version(db, app_id)
                if job is None or job.status != "working" or latest is None or latest.id != base_id:
                    return
                live_preview.publish(preview, live_session, base_id, live_session.project / "web" / visual_preview.MANIFEST)
                job.status = "success"
                job.message = "Live Flutter preview ready."
                job.payload = {}
            published = True
            return
        if action == "map":
            if settings.BUILD_RUNNER != "local":
                raise ProjectEditError("Visual editing requires the worker’s local Flutter SDK.")
            _progress(edit_id, "Refreshing widget editing data…")
            _run_preview_command(_command(project, "flutter pub get"), project)
            manifest = PREVIEW_ROOT / payload["preview_id"] / "web" / visual_preview.MANIFEST
            visual_preview.refresh_manifest(project, manifest)
            with SessionLocal.begin() as db:
                job = db.scalar(select(AppEdit).where(AppEdit.id == edit_id).with_for_update())
                if job and job.status == "working":
                    job.status = "success"
                    job.message = "Widget editing data is ready."
                    job.payload = {}
            published = True
            return
        original = project_inputs(project)
        files = original
        overrides = dict(config.project_files)
        reply = {
            "asset_replace": "Replaced the asset.",
            "preview": "Preview ready.", "restore": "Restored the selected version.",
            "text": "Saved the text changes.", "code": "Saved the Dart source.",
            "visual": "Saved the visual change.", "undo": "Undid the visual change.", "redo": "Redid the visual change.",
        }.get(action)
        design_context = None
        restyling = False
        edit_context = {}
        deterministic = None
        if payload.get("selection"):
            manifest = PREVIEW_ROOT / payload["preview_id"] / "web" / visual_preview.MANIFEST
            selection = widget_context(files, manifest, payload["selection"], base_id)
            edit_context["selection"] = selection
            if selection["shared"] and selection["scope"] is None:
                _answer_edit(app_id, base_id, edit_id,
                             "This widget is used in multiple places. Edit all instances, or select the instance’s enclosing widget for a local change?")
                return
            if selection["shared"] and selection["scope"] == "instance" and not selection["use_site"]:
                _answer_edit(app_id, base_id, edit_id,
                             "This selection maps to shared Dart source. Select a widget at the call site or describe which use to customize from its enclosing screen.")
                return
            if not (selection["shared"] and selection["scope"] == "instance"):
                deterministic = simple_widget_edit(prompt, selection["id"], payload.get("assets", {}))
                site = visual_preview.editor_manifest(manifest).get(selection["id"], {}) if deterministic else {}
                if deterministic and deterministic["operation"] == "property" and not any(
                    field["id"] == deterministic["property"] for field in site.get("properties", [])
                ):
                    deterministic = None
                if deterministic and deterministic["operation"] == "asset":
                    font = bool(deterministic["asset"]["family"])
                    supported = site.get("acceptsFont" if font else "acceptsImage", site.get("editable"))
                    types = {"Text"} if font else {"Image", "SvgPicture", "Icon"}
                    if not supported or selection["type"] not in types:
                        deterministic = None
            if not deterministic and not api_key:
                raise ProjectEditError("Enter an API key in App settings for this widget change.")
        if payload.get("assets"):
            attached = list(payload["assets"].values())
            metadata = []
            remaining = 8 * 1024 * 1024
            images = []
            for asset in attached:
                mime = MEDIA_TYPES[asset["extension"]]
                data = blobs[asset["blob_id"]]
                asset_context = {key: value for key, value in asset.items() if key != "blob_id"}
                if mime in {"image/png", "image/jpeg", "image/webp"} and len(data) <= min(remaining, 4 * 1024 * 1024):
                    images.append((mime, data))
                    asset_context["image_input"] = len(images)
                    remaining -= len(data)
                metadata.append(asset_context)
            edit_context["assets"] = metadata
            edit_context["images"] = images
        if deterministic:
            stage_preview(edit_id)
            _progress(edit_id, "Applying the change to Dart source…")
            _run_preview_command(_command(project, "flutter pub get"), project)
            path, replacement = visual_preview.change_source(project, manifest, deterministic)
            files = apply_changes(files, [ProjectChange(
                path=path, action="replace", before=files[path], after=replacement,
            )], normalize=False)
            reply = "Updated the selected widget."
        elif action == "edit":
            answers = [RequirementAnswer.model_validate(answer) for answer in payload.get("clarification_answers", [])]
            requested_preset = StyleId(payload["style_id"]) if payload.get("style_id") else None
            if payload.get("selection") and requested_preset:
                raise ProjectEditError("Clear the widget selection to apply a project-wide style.")
            restyling = bool(requested_preset and requested_preset != requirements.style_id)
            if restyling and requested_preset:
                requirements.style_id = requested_preset
                files = _apply_style(files, requested_preset)
            requirements.followup_answers = [*requirements.followup_answers, *answers][-24:]
            design_context = {
                **requirements.context(),
                "answers_for_this_request": [answer.model_dump() for answer in answers],
                "requested_preset": requested_preset,
            }
            try:
                plan, revised = _plan(files, history, prompt, provider, api_key, requirements=design_context, **edit_context)
            except ProjectEditError:
                raise
            except Exception as error:
                raise ProjectEditError(GenerationOrchestrator._provider_error_message(provider, error)) from error
            if plan.answer and not requested_preset:
                _answer_edit(app_id, base_id, edit_id, plan.answer)
                return
            files = revised
            if not requested_preset and plan.style_id and plan.style_id != requirements.style_id:
                restyling = True
                requirements.style_id = plan.style_id
                files = _apply_style(files, plan.style_id)
                design_context.update(requirements.context(), requested_preset=plan.style_id)
            if not plan.changes and (not restyling or not has_style_theme(files)):
                raise ProjectEditError(plan.summary or "Wally couldn’t find a change to apply.")
            if plan.changes and plan.summary:
                reply = plan.summary
            else:
                reply = "Updated your app’s style." if restyling else "Updated your app."
            stage_preview(edit_id)
        elif action in {"text", "code", "visual"}:
            if action == "visual":
                if settings.BUILD_RUNNER != "local":
                    raise ProjectEditError("Visual editing requires the worker’s local Flutter SDK.")
                _progress(edit_id, "Applying the change to Dart source…")
                _run_preview_command(_command(project, "flutter pub get"), project)
                manifest = PREVIEW_ROOT / payload["preview_id"] / "web" / visual_preview.MANIFEST
                operation = payload["operation"]
                if operation["operation"] == "asset":
                    operation = {**operation, "asset": available_assets[operation["asset_id"]]}
                path, replacement = visual_preview.change_source(project, manifest, operation)
            else:
                path = payload.get("path", WIDGET)
                replacement = payload["source"]
            source = files.get(path)
            if source is None:
                raise ProjectEditError("This Dart file does not exist in the current version.")
            if replacement == source and action == "visual":
                with SessionLocal.begin() as db:
                    job = db.scalar(select(AppEdit).where(AppEdit.id == edit_id).with_for_update())
                    if job and job.status == "working":
                        job.status = "success"
                        job.message = "No changes to save."
                        job.payload = {}
                return
            if replacement == source:
                raise ProjectEditError("There are no changes to save.")
            files = apply_changes(
                files, [ProjectChange(path=path, action="replace", before=source, after=replacement)],
                normalize=action == "text", allow_empty=action == "code",
            )

        project_assets, files = _prepare_assets(project, files, available_assets, blobs)
        if edit_context.get("assets") and action == "edit" and not deterministic and plan.changes:
            changed_source = {path: text for path, text in files.items() if text != original.get(path)}
            if not referenced_assets(changed_source, available_assets).keys() & payload["assets"].keys():
                raise ProjectEditError("The proposed edit didn’t use any of the supplied assets in its changes.")
        _write_changes(project, original, files)
        assets_unchanged = project_assets == base_assets
        can_restart = assets_unchanged and action in live_preview.LIVE_ACTIONS
        # An asset revision must be validated and compiled with its own asset bundle.
        resident = live_preview.for_revision(app_id, base_id) if can_restart else None
        if resident:
            if action != "visual":
                _run_preview_command(_command(project, "flutter pub get"), project)
            originals = visual_preview.instrument(project)
            if originals:
                _progress(edit_id, "Hot restarting the Flutter preview…")
                try:
                    live_preview.restart_from(resident, project)
                    live_session = resident
                except live_preview.LivePreviewUnavailable as error:
                    logger.info("Live restart unavailable for %s: %s", edit_id, error)
                finally:
                    visual_preview.restore(project, originals, keep_manifest=live_session is not None)
        if action == "preview":
            message = "Preparing the browser preview…"
        else:
            message = "Checking Dart and rebuilding the browser preview…"
        try:
            if live_session is None:
                _progress(edit_id, message)
                _validate_and_render(project, edit_id, action=action, dependencies_ready=action == "visual" and files.get("pubspec.yaml") == original.get("pubspec.yaml"))
        except subprocess.CalledProcessError as error:
            if action not in {"edit", "preview"} or not api_key or deterministic:
                raise
            output = _compiler_error_summary(error.output or "")[:4500]
            logger.info("Project edit %s needs a Flutter repair: %s", edit_id, output[:1500])
            _progress(edit_id, "Asking the AI provider to repair a Flutter error…", repairing=True)
            try:
                plan, repaired = _plan(files, history, prompt, provider, api_key, output,
                                       timeout=REPAIR_TIMEOUT, requirements=design_context, **edit_context)
            except TimeoutError as repair_error:
                raise ProjectEditError(REPAIR_TIMEOUT_MESSAGE) from repair_error
            except ProjectEditError:
                raise
            except Exception as repair_error:
                detail = GenerationOrchestrator._provider_error_message(provider, repair_error)
                raise ProjectEditError(f"Flutter repair couldn’t finish. {detail}") from repair_error
            if not plan.changes:
                raise ProjectEditError(plan.summary or "Wally couldn’t repair the compilation error.") from error
            if repaired == files:
                raise ProjectEditError("Wally couldn’t repair the compilation error.") from error
            # The browser build may have instrumented the widget. Restore the
            # canonical source before applying a repair or rebuilding either target.
            for name, content in files.items():
                (project / name).write_text(content)
            shutil.rmtree(project / "build/web", ignore_errors=True)
            project_assets, repaired = _prepare_assets(project, repaired, available_assets, blobs)
            if payload.get("assets") and not project_assets.keys() & payload["assets"].keys():
                raise ProjectEditError("The repaired edit didn’t use any of the supplied assets.")
            _write_changes(project, files, repaired)
            files = repaired
            _progress(edit_id, "Checking the repaired Flutter project…")
            _validate_and_render(project, edit_id, action="edit")

        delta = {path: files.get(path) for path in original.keys() | files.keys()
                 if original.get(path) != files.get(path)}
        # Pin the validated Flutter inputs to this revision, including files
        # the edit did not touch. Keep prior deletions when restoring a revision.
        overrides.update({path: files.get(path) for path in original.keys() | files.keys()})
        lock = project / "pubspec.lock"
        if lock.is_file():
            overrides["pubspec.lock"] = lock.read_text()
        if restyling and not has_style_theme(files):
            raise ProjectEditError("Wally couldn’t connect the selected style to the Flutter app.")

        if live_session is None:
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
            if project_assets:
                metadata["assets"] = project_assets
            else:
                metadata.pop("assets", None)
            if requirements.style_id or requirements.answers or requirements.followup_answers:
                metadata["requirements"] = requirements.model_dump(mode="json")
            else:
                metadata.pop("requirements", None)
            if action == "preview" and not delta:
                live_preview.use_compiled_preview(PREVIEW_ROOT, app_id, base_id)
                latest.generation_metadata = metadata
            else:
                undo = metadata.get("visual_undo", [])
                redo = metadata.get("visual_redo", [])
                if action in {"visual", "edit", "asset_replace", "code", "text", "restore"}:
                    undo, redo = [*undo, latest.id], []
                elif action == "undo":
                    undo, redo = undo[:-1], [*redo, latest.id]
                elif action == "redo":
                    undo, redo = [*undo, latest.id], redo[:-1]
                else:
                    undo, redo = [], []
                metadata.update(edit_id=edit_id, visual_undo=undo, visual_redo=redo)
                new_version_id = generate_uuid()
                if live_session:
                    live_preview.publish(preview, live_session, new_version_id, project / "web" / visual_preview.MANIFEST)
                db.add(AppVersion(
                    id=new_version_id, app_id=app_id, version_number=latest.version_number + 1,
                    prompt=prompt[:2000], generated_code=config.generated_code, generation_metadata=metadata,
                ))
                if action == "asset_replace":
                    row = db.get(ProjectAsset, replacement_asset["id"])
                    if row is None or row.app_id != app_id:
                        raise ProjectEditError("This asset is no longer available.")
                    previous = row.blob_id
                    row.blob_id = replacement_asset["blob_id"]
                    discard_unreferenced_blob(db, app_id, previous)
                locked_app.generated_code = config.generated_code
                locked_app.updated_at = datetime.utcnow()
            job.status = "success"
            job.message = reply
            job.payload = {}
        published = True
    except Exception as error:
        if isinstance(error, (ProjectEditError, visual_preview.VisualEditError,
                              live_preview.LiveCompileError, live_preview.LivePreviewUnavailable)):
            message = str(error)
        elif isinstance(error, subprocess.TimeoutExpired):
            message = "Flutter took too long to check this change. Try a smaller request."
        elif isinstance(error, subprocess.CalledProcessError):
            logger.warning("Project edit %s failed Flutter validation: %s", edit_id, (error.output or "")[-2000:])
            diagnostics = _dart_compiler_diagnostics(error.output or "")
            detail = next((line for line in diagnostics if "lib/" in line), "")
            message = f"Flutter rejected the proposed change. Your saved version is unchanged. {detail[:300]}".rstrip()
        else:
            logger.exception("Project edit %s failed", edit_id)
            message = "Wally couldn’t complete this request. Try again."
        with SessionLocal.begin() as db:
            job = db.get(AppEdit, edit_id)
            if job and job.status in {"working", "queued"}:
                job.status = "error"
                job.message = message
                job.payload = {}
            if replacement_asset:
                discard_unreferenced_blob(db, app_id, replacement_asset["blob_id"])
    finally:
        if live_session and not published:
            live_session.close()
        if claimed:
            shutil.rmtree(project, ignore_errors=True)
        if claimed and not published:
            shutil.rmtree(preview, ignore_errors=True)
