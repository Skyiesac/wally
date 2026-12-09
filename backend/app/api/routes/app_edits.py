import logging
import re
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.project_access import require_project_access
from app.api.visual_edits import VisualEdit, WidgetId
from app.build import live_preview
from app.build.project_assets import describe_asset
from app.build.project_source import latest_app_version
from app.build.template_manager import FLUTTER_TEMPLATE_DIR, TemplateManager
from app.build.visual_preview import MANIFEST
from app.config import settings
from app.database import get_db
from app.generation.project_editor import editable_path
from app.generation.requirements import ProjectRequirements, RequirementAnswer
from app.generation.styles import StyleId
from app.generation.widget_context import simple_widget_edit
from app.models.app_models import App, AppEdit, AppVersion, ProjectAccess, ProjectAsset
from app.tasks.build_tasks import PREVIEW_ROOT
from app.tasks.edit_tasks import WIDGET, edit_app_project, expire_edit, legacy_prompt
from app.validation.validators import validate_dart_code

router = APIRouter(prefix="/api/apps", tags=["app edits"])
logger = logging.getLogger(__name__)


class WidgetSelection(BaseModel):
    widget: WidgetId
    scope: Literal["instance", "shared"] | None = None
    repeated: bool = False
    use_site: WidgetId | None = None


class EditRequest(BaseModel):
    id: UUID
    base_version_id: str
    action: Literal["edit", "preview", "restore", "text", "visual", "code", "undo", "redo", "map", "live"]
    prompt: str = Field(default="", max_length=2000)
    version_id: str | None = None
    source: str | None = Field(default=None, max_length=300_000)
    path: str | None = Field(default=None, max_length=250)
    preview_id: UUID | None = None
    visual: VisualEdit | None = None
    selection: WidgetSelection | None = None
    asset_ids: list[UUID] = Field(default_factory=list, max_length=8)
    clarification_answers: list[RequirementAnswer] = Field(default_factory=list, max_length=4)
    style_id: StyleId | None = None
    provider: Literal["openai", "anthropic", "gemini"] | None = None
    api_key: SecretStr | None = None


def _turn(edit: AppEdit) -> dict:
    return {"id": edit.id, "prompt": edit.prompt, "status": edit.status, "reply": edit.message, "action": edit.action}


def _live_available() -> bool:
    return (live_preview.worker_ready(PREVIEW_ROOT) if settings.use_build_worker else settings.BUILD_RUNNER == "local")


@router.get("/{app_id}/workspace")
def get_workspace(app_id: str, db: Session = Depends(get_db), x_wally_project_key: str | None = Header(None)) -> dict:
    require_project_access(db, app_id, x_wally_project_key)
    app = db.scalar(select(App).where(App.id == app_id).with_for_update())
    latest = latest_app_version(db, app_id)
    if app is None or latest is None:
        raise HTTPException(status_code=404, detail="App workspace not found.")
    active = db.scalars(select(AppEdit).where(
        AppEdit.app_id == app_id, AppEdit.status.in_(("queued", "working")),
    ).with_for_update()).all()
    for edit in active:
        expire_edit(edit)
    db.flush()
    edits = db.scalars(select(AppEdit).where(AppEdit.app_id == app_id)
                       .order_by(AppEdit.created_at, AppEdit.id)).all()
    versions = db.scalars(select(AppVersion).where(AppVersion.app_id == app_id)
                           .order_by(AppVersion.version_number.desc())).all()
    metadata = latest.generation_metadata or {}
    preview_id = live_preview.current_preview(PREVIEW_ROOT, app_id, latest.id, metadata.get("preview_id"))
    override = metadata.get("project_files", {})
    source = override.get(WIDGET)
    if WIDGET not in override:
        component = validate_dart_code(latest.generated_code).component_name
        source = (TemplateManager(FLUTTER_TEMPLATE_DIR).generated_widget_source(latest.generated_code, component)
                  if component else None)
    preview_edit = next((edit for edit in reversed(edits) if edit.action == "preview" and edit.base_version_id == latest.id), None)
    map_edit = next((edit for edit in reversed(edits) if edit.action == "map" and edit.base_version_id == latest.id), None)
    live_edit = next((edit for edit in reversed(edits) if edit.action == "live" and edit.base_version_id == latest.id), None)
    history = [(edit.created_at, _turn(edit)) for edit in edits if edit.action not in {"preview", "map", "live"}]
    history.extend((version.created_at, {
        "id": version.id, "action": "edit", "prompt": prompt, "status": "success", "reply": "Version saved.",
    }) for version in versions if (prompt := legacy_prompt(version)))
    result = {
        "id": app.id,
        "name": app.name,
        "original_prompt": app.original_prompt,
        "requirements": ProjectRequirements.model_validate(metadata.get("requirements", {})).model_dump(mode="json"),
        "version_id": latest.id,
        "source": source or "",
        "preview_id": preview_id,
        "active": next((_turn(edit) for edit in edits if edit.status in {"queued", "working"}), None),
        "preview_failed": preview_edit.message if preview_edit and preview_edit.status == "error" else None,
        "visual_map_failed": map_edit.message if map_edit and map_edit.status == "error" else None,
        "live_preview_available": _live_available(),
        "live_preview_failed": live_edit.message if live_edit and live_edit.status == "error" else None,
        "history": [turn for _, turn in sorted(history, key=lambda item: item[0])],
        "can_undo": bool(metadata.get("visual_undo")),
        "can_redo": bool(metadata.get("visual_redo")),
        "versions": [{"id": version.id, "number": version.version_number, "prompt": version.prompt} for version in versions],
    }
    db.commit()
    return result


@router.post("/{app_id}/edits", status_code=202)
def submit_edit(
    app_id: str, request: EditRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db),
    x_wally_project_key: str | None = Header(None),
) -> dict:
    app = db.scalar(select(App).where(App.id == app_id).with_for_update())
    if app is None:
        raise HTTPException(status_code=404, detail="App workspace not found.")
    require_project_access(db, app_id, x_wally_project_key)
    edit_id = str(request.id)
    previous = db.get(AppEdit, edit_id)
    if previous is not None:
        if previous.app_id != app_id:
            raise HTTPException(status_code=409, detail="This request is already associated with another app.")
        return _turn(previous)
    latest = latest_app_version(db, app_id)
    if latest is None or latest.id != request.base_version_id:
        raise HTTPException(status_code=409, detail="This app has a newer version. Review it and try again.")

    ensure_idle(db, app_id)

    prompt = request.prompt.strip()
    payload = {}
    if request.action == "edit":
        payload = {
            "clarification_answers": [answer.model_dump() for answer in request.clarification_answers],
            "style_id": request.style_id,
        }
    if request.action == "restore":
        version = db.get(AppVersion, request.version_id) if request.version_id else None
        if version is None or version.app_id != app_id:
            raise HTTPException(status_code=404, detail="This project version was not found.")
        if version.id == latest.id:
            raise HTTPException(status_code=422, detail="That version is already current.")
        payload = {"version_id": version.id}
        prompt = f"Restore version {version.version_number}"
    if request.action == "text":
        if not request.source:
            raise HTTPException(status_code=422, detail="There are no text changes to save.")
        payload = {"source": request.source}
        prompt = "Edit preview text"
    if request.action == "code":
        if (
            not request.path or not request.path.endswith(".dart") or
            not editable_path(request.path) or request.source is None
        ):
            raise HTTPException(status_code=422, detail="Choose an existing Dart file to save.")
        payload = {"path": request.path, "source": request.source}
        prompt = f"Edit {request.path}"
    metadata = latest.generation_metadata or {}
    if request.action in {"visual", "map"} or request.selection:
        preview_id = str(request.preview_id)
        current = live_preview.current_preview(PREVIEW_ROOT, app_id, latest.id, metadata.get("preview_id"))
        if (preview_id != current or
                not (PREVIEW_ROOT / preview_id / "web" / MANIFEST).is_file()):
            raise HTTPException(status_code=409, detail="Open the current visual preview and try again.")
    if request.selection:
        if request.action != "edit":
            raise HTTPException(422, "Widget context can only be attached to an AI edit.")
        payload.update(selection=request.selection.model_dump(), preview_id=preview_id)
    selected_ids = {str(asset) for asset in request.asset_ids}
    if request.visual and request.visual.operation == "asset":
        selected_ids.add(str(request.visual.asset_id))
    if selected_ids or (request.action == "edit" and "@" in prompt and db.get(ProjectAccess, app_id)):
        require_project_access(db, app_id, x_wally_project_key, enrolled=True)
        pinned = metadata.get("assets", {})
        rows = db.scalars(select(ProjectAsset).where(ProjectAsset.app_id == app_id)).all()
        assets = {}
        for row in rows:
            if row.deleted and row.id not in pinned:
                continue
            asset = describe_asset(row)
            if row.id in pinned:
                asset["blob_id"] = pinned[row.id]["blob_id"]
            if row.id in selected_ids or (request.action == "edit" and mentions_asset(prompt, row.name)):
                assets[row.id] = asset
        unresolved = prompt
        if request.action == "edit":
            for asset in assets.values():
                unresolved = asset_mention(asset["name"]).sub("", unresolved)
            if re.search(r'(?<![\w@])@(?:"[^"\n]+"|[A-Za-z0-9_.-]+\.(?:png|jpe?g|webp|svg|ttf|otf)\b)', unresolved, re.I):
                raise HTTPException(422, "An @mention doesn’t match a current project asset.")
        if selected_ids - assets.keys():
            raise HTTPException(422, "An attached asset is no longer available in this project.")
        if len(assets) > 8:
            raise HTTPException(422, "Attach up to eight assets at a time.")
        if assets:
            payload["assets"] = assets
    if request.action == "edit":
        simple = request.selection and simple_widget_edit(prompt, request.selection.widget, payload.get("assets", {}))
        if not prompt or (not simple and (not request.provider or not request.api_key)):
            raise HTTPException(422, "Enter a request and an API key to edit this app.")
    if request.action == "map":
        payload = {"preview_id": preview_id}
        prompt = "Refresh widget editing data"
    if request.action == "visual":
        if not request.visual:
            raise HTTPException(status_code=422, detail="Choose a visual edit to apply.")
        payload.update(preview_id=preview_id, operation=request.visual.model_dump(mode="json"))
        prompt = {
            "property": "Edit widget property", "resize": "Resize widget", "insert": "Insert widget",
            "asset": "Apply asset to widget", "move": "Move widget", "duplicate": "Duplicate widget", "delete": "Delete widget",
        }[request.visual.operation]
    if request.action in {"undo", "redo"}:
        stack = metadata.get(f"visual_{request.action}", [])
        target = db.get(AppVersion, stack[-1]) if stack else None
        if target is None or target.app_id != app_id:
            raise HTTPException(status_code=409, detail="There is no visual change in that direction.")
        payload = {"version_id": target.id}
        prompt = f"{request.action.title()} visual change"
    if request.action == "preview":
        prompt = "Prepare preview"
    if request.action == "live":
        if not _live_available():
            raise HTTPException(status_code=503, detail="The live Flutter worker is unavailable. The compiled preview is ready.")
        prompt = "Start live Flutter preview"
    edit = AppEdit(id=edit_id, app_id=app_id, base_version_id=latest.id, action=request.action,
                   prompt=prompt, payload=payload, status="queued", message="Waiting for the Flutter worker…")
    key = request.api_key.get_secret_value() if request.api_key else None
    return enqueue_edit(db, edit, background_tasks, request.provider, key)


def asset_mention(name: str) -> re.Pattern:
    literal = re.escape(name)
    return re.compile(r'(?<![\w@])@(?:["“]' + literal + r'["”]|' + literal
                      + r'(?![\w-]|\.[\w]))', re.IGNORECASE)


def mentions_asset(prompt: str, name: str) -> bool:
    return bool(asset_mention(name).search(prompt))


def ensure_idle(db: Session, app_id: str) -> None:
    active = db.scalars(select(AppEdit).where(
        AppEdit.app_id == app_id, AppEdit.status.in_(("queued", "working")),
    ).with_for_update()).all()
    for edit in active:
        expire_edit(edit)
        if edit.status in {"queued", "working"}:
            raise HTTPException(status_code=409, detail="Another change is already in progress for this app.")


def enqueue_edit(db: Session, edit: AppEdit, background_tasks: BackgroundTasks,
                 provider: str | None = None, key: str | None = None) -> dict:
    edit_id = edit.id
    db.add(edit)
    db.commit()
    try:
        if settings.use_build_worker:
            edit_app_project.apply_async(args=(edit_id, provider, key), argsrepr="<redacted>", retry=False)
        else:
            background_tasks.add_task(edit_app_project.run, edit_id, provider, key)
    except Exception:
        logger.exception("Could not queue project edit %s", edit_id)
        edit.status = "error"
        edit.message = "Wally couldn’t reach the editing worker. Try again."
        edit.payload = {}
        db.commit()
    return _turn(edit)
