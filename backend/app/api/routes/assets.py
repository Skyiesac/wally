from hashlib import sha256
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.project_access import require_project_access
from app.api.routes.app_edits import enqueue_edit, ensure_idle
from app.build.project_assets import (
    FONT_EXTENSIONS, KINDS, MAX_ASSET_BYTES, MAX_PROJECT_ASSET_BYTES, MEDIA_TYPES,
    asset_filename, describe_asset, discard_unreferenced_blob, saved_asset_entries, validate_asset,
)
from app.build.project_source import latest_app_version
from app.database import get_db
from app.models.app_models import App, AppEdit, AssetBlob, ProjectAsset

router = APIRouter(prefix="/api/apps/{app_id}/assets", tags=["project assets"])


class AssetDetails(BaseModel):
    name: str = Field(max_length=120)
    kind: str = Field(max_length=20)


def project(db: Session, app_id: str, key: str | None, *, lock: bool = False):
    stmt = select(App).where(App.id == app_id)
    if lock:
        stmt = stmt.with_for_update()
    app = db.scalar(stmt)
    if app is None:
        raise HTTPException(404, "Project not found.")
    require_project_access(db, app_id, key, enrolled=True)
    latest = latest_app_version(db, app_id)
    return latest, (latest.generation_metadata or {}).get("assets", {}) if latest else {}


def find_asset(db: Session, app_id: str, asset_id: UUID, *, include_deleted: bool = False) -> ProjectAsset:
    row = db.get(ProjectAsset, str(asset_id))
    if row is None or row.app_id != app_id or (row.deleted and not include_deleted):
        raise HTTPException(404, "Asset not found in this project.")
    return row


def public_asset(row: ProjectAsset, referenced: dict) -> dict:
    asset = describe_asset(row)
    pinned = referenced.get(row.id)
    effective = pinned["blob_id"] if pinned else asset["blob_id"]
    revision = sha256(repr((row.id, row.name, row.kind, row.blob_id, effective, row.deleted)).encode()).hexdigest()
    return {
        **asset, "blob_id": effective, "revision": revision,
        "referenced": pinned is not None, "archived": row.deleted,
    }


def check_revision(row: ProjectAsset, referenced: dict, expected: str | None) -> None:
    if expected != '"' + public_asset(row, referenced)["revision"] + '"':
        raise HTTPException(409, "This asset changed. Open its current details and try again.")


def same_format(first: str, second: str) -> bool:
    return first == second or {first, second} == {"jpg", "jpeg"}


def validate_details(db: Session, app_id: str, name: str, kind: str, asset_id: str | None = None) -> str:
    try:
        _, extension = asset_filename(name)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    if kind not in KINDS or (kind == "Font") != (extension in FONT_EXTENSIONS):
        raise HTTPException(422, "Choose an asset type that matches the file format.")
    existing = db.scalar(select(ProjectAsset.id).where(
        ProjectAsset.app_id == app_id, func.lower(ProjectAsset.name) == name.lower(), ~ProjectAsset.deleted,
    ))
    if existing and existing != asset_id:
        raise HTTPException(409, "An asset already uses that filename.")
    return extension


async def read_upload(request: Request, filename: str) -> tuple[bytes, str]:
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_ASSET_BYTES:
            raise HTTPException(413, "Each asset can be up to 8 MB.")
        content.extend(chunk)
    try:
        _, extension = validate_asset(filename, content)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return bytes(content), extension


def store_blob(db: Session, app_id: str, content: bytes) -> AssetBlob:
    size = db.scalar(select(func.coalesce(func.sum(func.length(AssetBlob.content)), 0)).where(AssetBlob.app_id == app_id))
    if size + len(content) > MAX_PROJECT_ASSET_BYTES:
        raise HTTPException(413, "This project has reached its 150 MB asset storage limit.")
    blob = AssetBlob(app_id=app_id, content=content)
    db.add(blob)
    db.flush()
    return blob


@router.get("")
def list_assets(app_id: str, x_wally_project_key: str | None = Header(None), db: Session = Depends(get_db)):
    _, referenced = project(db, app_id, x_wally_project_key)
    rows = db.scalars(select(ProjectAsset).where(ProjectAsset.app_id == app_id).order_by(ProjectAsset.name)).all()
    return [public_asset(row, referenced) for row in rows if not row.deleted or row.id in referenced]


@router.post("", status_code=201)
async def upload_asset(app_id: str, name: str, request: Request, kind: str | None = None,
                       x_wally_project_key: str | None = Header(None), db: Session = Depends(get_db)):
    project(db, app_id, x_wally_project_key)
    content, extension = await read_upload(request, name)
    _, referenced = project(db, app_id, x_wally_project_key, lock=True)
    ensure_idle(db, app_id)
    kind = kind or ("Font" if extension in FONT_EXTENSIONS else "Image")
    validate_details(db, app_id, name, kind)
    blob = store_blob(db, app_id, content)
    row = ProjectAsset(app_id=app_id, blob_id=blob.id, name=name, extension=extension, kind=kind)
    db.add(row)
    db.flush()
    result = public_asset(row, referenced)
    db.commit()
    return result


@router.get("/{asset_id}/content")
def get_asset(app_id: str, asset_id: UUID, download: bool = False,
              x_wally_project_key: str | None = Header(None), db: Session = Depends(get_db)):
    _, referenced = project(db, app_id, x_wally_project_key)
    row = find_asset(db, app_id, asset_id, include_deleted=True)
    if row.deleted and row.id not in referenced:
        raise HTTPException(404, "Asset not found in this project.")
    pinned = referenced.get(row.id)
    blob = db.get(AssetBlob, pinned["blob_id"] if pinned else row.blob_id)
    if blob is None or blob.app_id != app_id:
        raise HTTPException(404, "Asset file not found.")
    disposition = "attachment" if download else "inline"
    return Response(blob.content, media_type=MEDIA_TYPES[row.extension], headers={
        "Content-Disposition": f'{disposition}; filename="{row.name}"',
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


@router.patch("/{asset_id}")
def update_asset(app_id: str, asset_id: UUID, details: AssetDetails,
                 x_wally_project_key: str | None = Header(None), if_match: str | None = Header(None),
                 db: Session = Depends(get_db)):
    _, referenced = project(db, app_id, x_wally_project_key, lock=True)
    ensure_idle(db, app_id)
    row = find_asset(db, app_id, asset_id)
    check_revision(row, referenced, if_match)
    if not same_format(validate_details(db, app_id, details.name, details.kind, row.id), row.extension):
        raise HTTPException(422, "Keep the original file format when renaming an asset.")
    row.name, row.kind = details.name, details.kind
    result = public_asset(row, referenced)
    db.commit()
    return result


@router.put("/{asset_id}")
async def replace_asset(app_id: str, asset_id: UUID, filename: str, base_version_id: str,
                        request: Request, background_tasks: BackgroundTasks,
                        x_wally_project_key: str | None = Header(None), if_match: str | None = Header(None),
                        db: Session = Depends(get_db)):
    project(db, app_id, x_wally_project_key)
    content, extension = await read_upload(request, filename)
    latest, referenced = project(db, app_id, x_wally_project_key, lock=True)
    if latest is None or latest.id != base_version_id:
        raise HTTPException(409, "This project has a newer version. Refresh and try again.")
    ensure_idle(db, app_id)
    row = find_asset(db, app_id, asset_id, include_deleted=True)
    if row.deleted and row.id not in referenced:
        raise HTTPException(404, "Asset not found in this project.")
    check_revision(row, referenced, if_match)
    if not same_format(extension, row.extension):
        raise HTTPException(422, f"Choose a .{row.extension} file to replace this asset.")
    current = db.get(AssetBlob, referenced.get(row.id, {}).get("blob_id", row.blob_id))
    if current and current.content == content:
        return {"edit": None}
    blob = store_blob(db, app_id, content)
    if row.id in referenced:
        asset = {**describe_asset(row), "blob_id": blob.id}
        edit = AppEdit(
            id=str(uuid4()), app_id=app_id, base_version_id=latest.id, action="asset_replace",
            prompt=f"Replace {row.name}", payload={"asset": asset}, status="queued",
            message="Waiting for the Flutter worker…",
        )
        queued = enqueue_edit(db, edit, background_tasks)
        if queued["status"] == "error":
            discard_unreferenced_blob(db, app_id, blob.id)
            db.commit()
        return {"edit": queued}
    previous = row.blob_id
    row.blob_id = blob.id
    discard_unreferenced_blob(db, app_id, previous)
    db.commit()
    return {"edit": None}


@router.delete("/{asset_id}")
def delete_asset(app_id: str, asset_id: UUID, confirm_referenced: bool = False,
                 x_wally_project_key: str | None = Header(None), if_match: str | None = Header(None),
                 db: Session = Depends(get_db)):
    _, referenced = project(db, app_id, x_wally_project_key, lock=True)
    ensure_idle(db, app_id)
    row = find_asset(db, app_id, asset_id)
    check_revision(row, referenced, if_match)
    if row.id in referenced and not confirm_referenced:
        raise HTTPException(409, "This asset is used in the app. Confirm to remove it from the library.")
    previous = row.blob_id
    if row.id in referenced or any(entry["id"] == row.id for entry in saved_asset_entries(db, app_id)):
        row.deleted = True
    else:
        db.delete(row)
        discard_unreferenced_blob(db, app_id, previous)
    db.commit()
    return {"removed": True}
