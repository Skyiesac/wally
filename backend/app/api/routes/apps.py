from datetime import datetime
import uuid
from tempfile import TemporaryDirectory
from typing import List

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.project_access import issue_project_key, require_project_access
from app.api.routes.app_edits import ensure_idle
from app.api.routes.generation import to_generation_response
from app.api.schemas import AppResponse, CreateAppRequest, GenerationResponse, RefineAppRequest, SaveAppSourceRequest
from app.build.project_source import ProjectSource, app_project_config, latest_app_version, read_project_source
from app.build.template_manager import FLUTTER_TEMPLATE_DIR, TemplateManager
from app.database import get_db
from app.generation.orchestrator import GenerationOrchestrator, GenerationRequest as GenRequest
from app.generation.requirements import ProjectRequirements
from app.models.app_models import App, AppEdit, AppVersion, Build, User
from app.validation.validators import validate_dart_code

router = APIRouter(prefix="/api/apps", tags=["apps"])


@router.post("", response_model=AppResponse)
async def create_app(request: CreateAppRequest, db: Session = Depends(get_db)):
    """Create new app."""
    if db.get(User, request.user_id) is None:
        raise HTTPException(status_code=404, detail="User not found")
    app_id = str(uuid.uuid4())
    app = App(
        id=app_id,
        user_id=request.user_id,
        name=request.name,
        description=request.description,
        original_prompt=request.prompt,
        generated_code=request.generated_code,
        package_name=TemplateManager.sanitize_package_name(app_id),
    )
    db.add(app)
    db.flush()
    key = issue_project_key(db, app.id)
    metadata = {"requirements": request.requirements.model_dump(mode="json")} if (
        request.requirements.style_id or request.requirements.answers
    ) else None
    original_code = request.original_generated_code
    if original_code is not None and original_code != request.generated_code:
        db.add(
            AppVersion(
                id=str(uuid.uuid4()),
                app_id=app.id,
                version_number=1,
                prompt=request.prompt,
                generated_code=original_code,
                generation_metadata=metadata,
            )
        )
    else:
        original_code = None
    db.add(
        AppVersion(
            id=str(uuid.uuid4()),
            app_id=app.id,
            version_number=2 if original_code is not None else 1,
            prompt=request.prompt,
            generated_code=request.generated_code,
            generation_metadata=metadata,
        )
    )
    db.commit()
    db.refresh(app)
    return AppResponse.model_validate(app).model_copy(update={"project_key": key})


@router.get("", response_model=List[AppResponse])
async def list_apps(user_id: str, db: Session = Depends(get_db)):
    """List user's apps."""
    return (
        db.query(App)
        .filter(App.user_id == user_id)
        .order_by(App.created_at.desc())
        .all()
    )


@router.get("/{app_id}", response_model=AppResponse)
async def get_app(app_id: str, db: Session = Depends(get_db), x_wally_project_key: str | None = Header(default=None)):
    require_project_access(db, app_id, x_wally_project_key)
    """Get app details."""
    app = db.query(App).filter(App.id == app_id).first()
    if app is None:
        raise HTTPException(status_code=404, detail="App not found")
    return app


@router.get("/{app_id}/project", response_model=ProjectSource)
def get_app_project(app_id: str, revision_id: str | None = None, db: Session = Depends(get_db), x_wally_project_key: str | None = Header(default=None)):
    require_project_access(db, app_id, x_wally_project_key)
    app = db.get(App, app_id)
    if app is None:
        raise HTTPException(status_code=404, detail="App not found")
    revision = db.get(AppVersion, revision_id) if revision_id else None
    if revision_id and (revision is None or revision.app_id != app_id):
        raise HTTPException(status_code=404, detail="Project version not found")
    try:
        config = app_project_config(db, app, "1.0.0", revision)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    with TemporaryDirectory(prefix="wally-project-") as project:
        TemplateManager(FLUTTER_TEMPLATE_DIR).prepare_project(config, project)
        return read_project_source(project)


def save_app_source(db: Session, app_id: str, base_source: str, code: str, prompt: str) -> App:
    app = db.scalar(select(App).where(App.id == app_id).with_for_update().execution_options(populate_existing=True))
    if app is None:
        raise HTTPException(status_code=404, detail="App not found")
    ensure_idle(db, app_id)
    latest = latest_app_version(db, app_id)
    if latest and (latest.generation_metadata or {}).get("project_files"):
        raise HTTPException(status_code=409, detail="Open the app workspace to update this project.")
    if app.generated_code == code:
        return app
    if app.generated_code != base_source:
        raise HTTPException(status_code=409, detail="This app was updated elsewhere. Your changes could not be saved.")

    last_version = db.scalar(select(func.max(AppVersion.version_number)).where(AppVersion.app_id == app_id))
    app.generated_code = code
    app.updated_at = datetime.utcnow()
    db.add(AppVersion(
        id=str(uuid.uuid4()),
        app_id=app.id,
        version_number=(last_version or 0) + 1,
        prompt=prompt,
        generated_code=code,
        generation_metadata=latest.generation_metadata if latest else None,
    ))
    db.commit()
    return app


@router.put("/{app_id}/source", response_model=AppResponse)
def update_app_source(app_id: str, request: SaveAppSourceRequest, db: Session = Depends(get_db), x_wally_project_key: str | None = Header(default=None)):
    require_project_access(db, app_id, x_wally_project_key)
    validation = validate_dart_code(request.generated_code)
    if not validation.is_valid:
        raise HTTPException(status_code=422, detail="Wally couldn’t save this version of the generated app.")
    return save_app_source(db, app_id, request.base_source, request.generated_code, request.prompt)


@router.put("/{app_id}/refine", response_model=GenerationResponse)
async def refine_app(app_id: str, request: RefineAppRequest, db: Session = Depends(get_db), x_wally_project_key: str | None = Header(default=None)):
    require_project_access(db, app_id, x_wally_project_key)
    """Refine existing app."""
    app = db.query(App).filter(App.id == app_id).first()
    if app is None:
        raise HTTPException(status_code=404, detail="App not found")
    base_source = app.generated_code
    combined_prompt = (
        f"Modify this Flutter code:\n{base_source}\n\n"
        f"User request: {request.refinement_prompt}"
    )
    orchestrator = GenerationOrchestrator()
    gen_request = GenRequest(
        prompt=combined_prompt,
        provider=request.provider,
        api_key=request.api_key,
        requirements=ProjectRequirements.model_validate(
            ((latest.generation_metadata or {}) if (latest := latest_app_version(db, app_id)) else {})
            .get("requirements", {}),
        ),
    )
    result = await orchestrator.generate(gen_request)
    if request.save and result.success and result.generated_code is not None:
        save_app_source(db, app_id, base_source, result.generated_code, combined_prompt)
    return to_generation_response(result)


@router.delete("/{app_id}")
async def delete_app(app_id: str, db: Session = Depends(get_db), x_wally_project_key: str | None = Header(default=None)):
    require_project_access(db, app_id, x_wally_project_key)
    """Delete app."""
    app = db.query(App).filter(App.id == app_id).first()
    if app is None:
        raise HTTPException(status_code=404, detail="App not found")
    db.query(Build).filter(Build.app_id == app_id).delete()
    db.query(AppEdit).filter(AppEdit.app_id == app_id).delete()
    db.query(AppVersion).filter(AppVersion.app_id == app_id).delete()
    db.delete(app)
    db.commit()
    return {"message": "App deleted"}
