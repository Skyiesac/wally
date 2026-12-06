import logging
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.build.project_source import latest_app_version
from app.build.template_manager import FLUTTER_TEMPLATE_DIR, TemplateManager
from app.config import settings
from app.database import get_db
from app.models.app_models import App, AppEdit, AppVersion
from app.tasks.build_tasks import PREVIEW_ROOT
from app.tasks.edit_tasks import WIDGET, edit_app_project, expire_edit, legacy_prompt
from app.validation.validators import validate_dart_code

router = APIRouter(prefix="/api/apps", tags=["app edits"])
logger = logging.getLogger(__name__)


class EditRequest(BaseModel):
    id: UUID
    base_version_id: str
    action: Literal["edit", "preview", "restore", "text"]
    prompt: str = Field(default="", max_length=2000)
    version_id: str | None = None
    source: str | None = Field(default=None, max_length=300_000)
    provider: Literal["openai", "anthropic", "gemini"] | None = None
    api_key: SecretStr | None = None


def _turn(edit: AppEdit) -> dict:
    return {"id": edit.id, "prompt": edit.prompt, "status": edit.status, "reply": edit.message, "action": edit.action}


@router.get("/{app_id}/workspace")
def get_workspace(app_id: str, db: Session = Depends(get_db)) -> dict:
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
    preview_id = metadata.get("preview_id")
    if preview_id and not (PREVIEW_ROOT / preview_id / "web/index.html").is_file():
        preview_id = None
    override = metadata.get("project_files", {})
    source = override.get(WIDGET)
    if WIDGET not in override:
        component = validate_dart_code(latest.generated_code).component_name
        source = (TemplateManager(FLUTTER_TEMPLATE_DIR).generated_widget_source(latest.generated_code, component)
                  if component else None)
    preview_edit = next((edit for edit in reversed(edits) if edit.action == "preview" and edit.base_version_id == latest.id), None)
    history = [(edit.created_at, _turn(edit)) for edit in edits if edit.action != "preview"]
    history.extend((version.created_at, {
        "id": version.id, "action": "edit", "prompt": prompt, "status": "success", "reply": "Version saved.",
    }) for version in versions if (prompt := legacy_prompt(version)))
    result = {
        "id": app.id,
        "name": app.name,
        "original_prompt": app.original_prompt,
        "version_id": latest.id,
        "source": source or "",
        "preview_id": preview_id,
        "active": next((_turn(edit) for edit in edits if edit.status in {"queued", "working"}), None),
        "preview_failed": preview_edit.message if preview_edit and preview_edit.status == "error" else None,
        "history": [turn for _, turn in sorted(history, key=lambda item: item[0])],
        "versions": [{"id": version.id, "number": version.version_number, "prompt": version.prompt} for version in versions],
    }
    db.commit()
    return result


@router.post("/{app_id}/edits", status_code=202)
def submit_edit(
    app_id: str, request: EditRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db),
) -> dict:
    app = db.scalar(select(App).where(App.id == app_id).with_for_update())
    if app is None:
        raise HTTPException(status_code=404, detail="App workspace not found.")
    edit_id = str(request.id)
    previous = db.get(AppEdit, edit_id)
    if previous is not None:
        if previous.app_id != app_id:
            raise HTTPException(status_code=409, detail="This request is already associated with another app.")
        return _turn(previous)
    latest = latest_app_version(db, app_id)
    if latest is None or latest.id != request.base_version_id:
        raise HTTPException(status_code=409, detail="This app has a newer version. Review it and try again.")

    active = db.scalars(select(AppEdit).where(
        AppEdit.app_id == app_id, AppEdit.status.in_(("queued", "working")),
    ).with_for_update()).all()
    for edit in active:
        expire_edit(edit)
        if edit.status in {"queued", "working"}:
            raise HTTPException(status_code=409, detail="Another change is already in progress for this app.")

    prompt = request.prompt.strip()
    payload = {}
    if request.action == "edit" and (not prompt or not request.provider or not request.api_key):
        raise HTTPException(status_code=422, detail="Enter a request and an API key to edit this app.")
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
    if request.action == "preview":
        prompt = "Prepare preview"
    edit = AppEdit(id=edit_id, app_id=app_id, base_version_id=latest.id, action=request.action,
                   prompt=prompt, payload=payload, status="queued", message="Waiting for the Flutter worker…")
    db.add(edit)
    db.commit()
    provider, key = request.provider, request.api_key.get_secret_value() if request.api_key else None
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
