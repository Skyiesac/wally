from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from fastapi.responses import FileResponse
from kombu.exceptions import OperationalError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.project_access import require_project_access
from app.api.schemas import BuildRequest, BuildResponse
from app.build.project_source import ProjectSource, app_project_config, latest_app_version, project_source_key
from app.build.template_manager import FLUTTER_TEMPLATE_DIR, TemplateManager
from app.config import settings
from app.database import get_db
from app.models.app_models import App, Build, BuildStatus, User
from app.storage.providers import LocalStorageProvider, get_storage_provider
from app.tasks.build_tasks import build_apk

router = APIRouter(prefix="/api/builds", tags=["builds"])


@router.post("", response_model=BuildResponse)
async def create_build(
    request: BuildRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    x_wally_project_key: str | None = Header(default=None),
):
    """Trigger APK build."""
    app = db.scalar(select(App).where(App.id == request.app_id).with_for_update())
    if app is None:
        raise HTTPException(status_code=404, detail="App not found")
    require_project_access(db, app.id, x_wally_project_key)
    user = db.get(User, app.user_id)
    enforce_build_credits = settings.ENVIRONMENT != "development"
    if enforce_build_credits and (user is None or user.build_credits <= 0):
        raise HTTPException(status_code=402, detail="Insufficient build credits")
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")

    revision = latest_app_version(db, app.id)
    if request.project_version_id and (revision is None or revision.id != request.project_version_id):
        raise HTTPException(status_code=409, detail="The project changed. Review the latest version before building.")
    try:
        config = app_project_config(db, app, request.version, revision)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    build_id = str(uuid.uuid4())
    build = Build(
        id=build_id,
        app_id=app.id,
        user_id=app.user_id,
        status=BuildStatus.PENDING,
        version=request.version,
        build_number=config.build_number,
        queued_at=datetime.utcnow(),
    )
    project_dir = f"/tmp/builds/{build_id}"
    template_manager = TemplateManager(FLUTTER_TEMPLATE_DIR)
    template_manager.prepare_project(config, project_dir)
    if revision and config.project_files:
        (Path(project_dir) / ".wally-versioned-project").touch()

    build.status = BuildStatus.QUEUED
    if enforce_build_credits:
        user.build_credits -= 1
    db.add(build)
    db.commit()
    db.refresh(build)
    if settings.use_build_worker:
        try:
            build_apk.apply_async(
                args=(build_id, request.provider, request.api_key),
                task_id=build_id,
                argsrepr=f"({build_id!r}, {request.provider!r}, <redacted>)",
            )
        except OperationalError:
            build.status = BuildStatus.FAILED
            build.completed_at = datetime.utcnow()
            build.error_log = "The build queue is unavailable. Check Redis and try again."
            if enforce_build_credits:
                user.build_credits += 1
            db.commit()
            raise HTTPException(status_code=503, detail=build.error_log) from None
    else:
        background_tasks.add_task(build_apk.run, build_id, request.provider, request.api_key)
    return build


@router.get("/{build_id}", response_model=BuildResponse)
async def get_build(build_id: str, db: Session = Depends(get_db)):
    """Get build status."""
    build = db.query(Build).filter(Build.id == build_id).first()
    if build is None:
        raise HTTPException(status_code=404, detail="Build not found")
    queue_timeout = timedelta(minutes=5 if settings.use_build_worker else 2)
    if (
        build.status == BuildStatus.QUEUED
        and build.started_at is None
        and datetime.utcnow() - build.queued_at > queue_timeout
    ):
        db.refresh(build, with_for_update=True)
        if build.status == BuildStatus.QUEUED and build.started_at is None:
            build.status = BuildStatus.FAILED
            build.error_log = build.error_log or "No worker picked up the build. Check that the APK worker is running, then select Build again."
            build.completed_at = datetime.utcnow()
        db.commit()
        db.refresh(build)
    response = BuildResponse(
        id=build.id,
        app_id=build.app_id,
        status=build.status.value,
        version=build.version,
        build_number=build.build_number,
        queued_at=build.queued_at,
    )
    if build.status == BuildStatus.SUCCESS and build.apk_path:
        response.apk_url = f"/api/builds/{build.id}/download"
    return response


@router.get("/{build_id}/download")
async def download_apk(build_id: str, db: Session = Depends(get_db)):
    """Download APK file."""
    build = db.query(Build).filter(Build.id == build_id).first()
    if build is None or build.status != BuildStatus.SUCCESS or not build.apk_path:
        raise HTTPException(status_code=404, detail="APK not available")
    storage = get_storage_provider()
    try:
        if isinstance(storage, LocalStorageProvider):
            local_path = storage.artifact_path(build.apk_path)
        else:
            local_path = f"/tmp/downloads/{build_id}.apk"
            await storage.download_file(build.apk_path, local_path)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="The APK file is missing. Build the app again.") from None
    except PermissionError:
        raise HTTPException(status_code=503, detail="Wally cannot read the APK in shared storage.") from None
    return FileResponse(
        local_path,
        media_type="application/vnd.android.package-archive",
        filename=f"{build.app.name}.apk",
    )


@router.get("/{build_id}/logs")
async def get_build_logs(build_id: str, db: Session = Depends(get_db)):
    """Get build logs."""
    build = db.query(Build).filter(Build.id == build_id).first()
    if build is None:
        raise HTTPException(status_code=404, detail="Build not found")
    return {"build_log": build.build_log, "error_log": build.error_log}


@router.get("/{build_id}/project", response_model=ProjectSource)
async def get_build_project(build_id: str, db: Session = Depends(get_db)):
    build = db.get(Build, build_id)
    if build is None or build.status != BuildStatus.SUCCESS or not build.apk_path:
        raise HTTPException(status_code=404, detail="No completed APK build was found.")
    storage = get_storage_provider()
    with TemporaryDirectory(prefix="wally-build-source-") as directory:
        path = Path(directory) / "project-source.json"
        try:
            await storage.download_file(project_source_key(build.id), str(path))
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Project source was not saved for this APK.") from None
        return ProjectSource.model_validate_json(path.read_bytes())
