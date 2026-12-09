import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app.api.project_access import require_project_access
from app.build.project_source import app_project_config, latest_app_version, project_paths, read_project_source
from app.build.template_manager import FLUTTER_TEMPLATE_DIR, TemplateManager
from app.database import get_db
from app.models.app_models import App, AppVersion

router = APIRouter(prefix="/api/apps/{app_id}", tags=["source export"])


def export_config(db: Session, app_id: str, revision_id: str | None, key: str | None):
    app = db.get(App, app_id)
    if app is None:
        raise HTTPException(404, "Project not found.")
    require_project_access(db, app_id, key)
    revision = db.get(AppVersion, revision_id) if revision_id else latest_app_version(db, app_id)
    if revision is None or revision.app_id != app_id:
        raise HTTPException(404, "Project version not found.")
    try:
        return revision, app_project_config(db, app, "1.0.0", revision)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@router.get("/source.zip")
def download_source(app_id: str, revision_id: str | None = None, x_wally_project_key: str | None = Header(None),
                    db: Session = Depends(get_db)):
    revision, config = export_config(db, app_id, revision_id, x_wally_project_key)
    with TemporaryDirectory(prefix="wally-project-") as directory:
        project = Path(directory)
        TemplateManager(FLUTTER_TEMPLATE_DIR).prepare_project(config, directory)
        bundle = TemporaryDirectory(prefix="wally-export-")
        output = Path(bundle.name) / "source.zip"
        try:
            with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
                for path in project_paths(project):
                    archive.write(path, path.relative_to(project).as_posix())
        except Exception:
            bundle.cleanup()
            raise
    return FileResponse(
        output, media_type="application/zip", filename=f"wally-project-v{revision.version_number}.zip",
        background=BackgroundTask(bundle.cleanup), headers={"Cache-Control": "private, no-store"},
    )


class GitHubSyncRequest(BaseModel):
    repository: str = Field(max_length=140, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}$")
    branch: str = Field(default="main", max_length=100, pattern=r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
    token: SecretStr = Field(min_length=10, max_length=512)
    revision_id: str


@router.post("/github-sync")
def sync_to_github(app_id: str, request: GitHubSyncRequest, x_wally_project_key: str | None = Header(None),
                   db: Session = Depends(get_db)):
    revision, config = export_config(db, app_id, request.revision_id, x_wally_project_key)
    if request.repository.split("/")[1] in {".", ".."} or any(
        part.startswith(".") or part.endswith((".lock", ".")) or ".." in part for part in request.branch.split("/")
    ):
        raise HTTPException(422, "Enter a valid GitHub repository and branch.")
    current = latest_app_version(db, app_id)
    if current.id != revision.id:
        raise HTTPException(409, "The project changed. Open the latest source before syncing.")
    token = request.token.get_secret_value()
    if not re.fullmatch(r"[A-Za-z0-9_]+", token):
        raise HTTPException(422, "Enter a GitHub access token.")

    # Keep the sync local to one folder in the chosen branch. Creating a new
    # subtree removes files dropped from Wally, including unused project assets.
    folder = f"wally/{app_id}"
    ref = quote(request.branch, safe="/")
    version_number = revision.version_number
    db.close()

    headers = {
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        with httpx.Client(base_url=f"https://api.github.com/repos/{request.repository}/git/",
                          headers=headers, timeout=20, follow_redirects=False) as client:
            sha = _github(client, "GET", f"ref/heads/{ref}")["object"]["sha"]
            head = _github(client, "GET", f"commits/{sha}")
            with TemporaryDirectory(prefix="wally-github-") as directory:
                TemplateManager(FLUTTER_TEMPLATE_DIR).prepare_project(config, directory)
                files = read_project_source(directory).files
            entries = []
            for file in files:
                mode = "100755" if file.path == "android/gradlew" else "100644"
                entry = {"path": file.path, "mode": mode, "type": "blob"}
                if file.base64 is not None:
                    blob = _github(client, "POST", "blobs", {"content": file.base64, "encoding": "base64"})
                    entry["sha"] = blob["sha"]
                else:
                    entry["content"] = file.text
                entries.append(entry)
            subtree = _github(client, "POST", "trees", {"tree": entries})["sha"]
            root = _github(client, "POST", "trees", {
                "base_tree": head["tree"]["sha"],
                "tree": [{"path": folder, "mode": "040000", "type": "tree", "sha": subtree}],
            })["sha"]
            if root == head["tree"]["sha"]:
                return {"sha": sha, "folder": folder, "changed": False}
            commit = _github(client, "POST", "commits", {
                "message": f"Sync Wally project version {version_number}", "tree": root, "parents": [sha],
            })["sha"]
            _github(client, "PATCH", f"refs/heads/{ref}", {"sha": commit, "force": False})
            return {"sha": commit, "folder": folder, "changed": True}
    except (httpx.RequestError, KeyError, ValueError) as error:
        raise HTTPException(502, "GitHub did not complete the sync. Try again.") from error


def _github(client: httpx.Client, method: str, path: str, body: dict | None = None) -> dict:
    response = client.request(method, path, **({"json": body} if body is not None else {}))
    if response.is_success:
        return response.json()
    if response.status_code in {401, 403, 404}:
        raise HTTPException(422, "Check the repository, existing branch, and token’s Contents write permission.")
    if response.status_code in {409, 422}:
        raise HTTPException(409, "GitHub rejected the update. Check branch protection or retry if the branch moved.")
    raise HTTPException(502, "GitHub did not complete the sync. Try again.")
