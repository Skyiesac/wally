from base64 import b64encode
from pathlib import Path
from zipfile import ZipFile

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.build.project_assets import asset_blobs
from app.build.template_manager import ProjectConfig
from app.generation.requirements import ProjectRequirements
from app.models.app_models import App, AppVersion, Build
from app.validation.validators import validate_dart_code


# Keep the project inputs and generated source, without SDK paths, tool caches,
# signing material, or compiled output directories.
PROJECT_FILES = (
    "pubspec.yaml",
    "pubspec.lock",
    "lib/**/*.dart",
    "assets/**/*",
    "web/index.html",
    "android/*.gradle.kts",
    "android/gradle.properties",
    "android/gradlew",
    "android/gradlew.bat",
    "android/gradle/wrapper/*",
    "android/app/*.gradle.kts",
    "android/app/src/**/*",
)


class ProjectFile(BaseModel):
    path: str
    text: str | None = None
    base64: str | None = None


class ProjectSource(BaseModel):
    files: list[ProjectFile]
    apk_entries: list[str] | None = None


def latest_app_version(db: Session, app_id: str) -> AppVersion | None:
    return db.scalar(select(AppVersion).where(AppVersion.app_id == app_id)
                     .order_by(AppVersion.version_number.desc()).limit(1))


def app_project_config(
    db: Session, app: App, version: str, revision: AppVersion | None = None,
) -> ProjectConfig:
    revision = revision or latest_app_version(db, app.id)
    source = revision.generated_code if revision else app.generated_code
    metadata = (revision.generation_metadata or {}) if revision else {}
    project_files = metadata.get("project_files", {})
    requirements = ProjectRequirements.model_validate(metadata.get("requirements", {}))
    component_name = validate_dart_code(source).component_name
    if component_name is None:
        raise ValueError("Generated code has no widget class")
    last_build = db.scalar(select(func.max(Build.build_number)).where(Build.app_id == app.id))
    return ProjectConfig(
        app_name=app.name,
        package_name=app.package_name,
        description=app.description or "",
        generated_code=source,
        component_name=component_name,
        version=version,
        build_number=(last_build or 0) + 1,
        project_files=project_files,
        project_assets=metadata.get("assets", {}),
        asset_blobs=asset_blobs(db, app.id, metadata.get("assets", {})),
        style_id=requirements.style_id,
    )


def project_source_key(build_id: str) -> str:
    return f"builds/{build_id}/project-source.json"


def project_paths(project: Path) -> list[Path]:
    paths = {path for pattern in PROJECT_FILES for path in project.glob(pattern)}
    return sorted(path for path in paths if path.is_file() and path.resolve().is_relative_to(project))


def read_project_source(project_dir: str, apk_path: str | None = None) -> ProjectSource:
    project = Path(project_dir).resolve()
    files = []
    for path in project_paths(project):
        relative = path.relative_to(project).as_posix()
        contents = path.read_bytes()
        try:
            files.append(ProjectFile(path=relative, text=contents.decode("utf-8")))
        except UnicodeDecodeError:
            files.append(ProjectFile(path=relative, base64=b64encode(contents).decode("ascii")))

    apk_entries = None
    if apk_path is not None:
        with ZipFile(apk_path) as apk:
            apk_entries = sorted(entry.filename for entry in apk.infolist() if not entry.is_dir())
    return ProjectSource(files=files, apk_entries=apk_entries)
