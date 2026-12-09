"""Browser-held project capabilities for Wally's workspace, which has no login session."""

import argparse
import hashlib
import secrets

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.app_models import App, ProjectAccess


def issue_project_key(db: Session, app_id: str) -> str:
    key = secrets.token_urlsafe(32)
    db.merge(ProjectAccess(app_id=app_id, key_hash=hashlib.sha256(key.encode()).hexdigest()))
    return key


def require_project_access(db: Session, app_id: str, key: str | None, *, enrolled: bool = False) -> None:
    access = db.get(ProjectAccess, app_id)
    if access is None and enrolled:
        raise HTTPException(403, "This project needs an access key before it can store assets.")
    if access is not None and not (
        key and len(key) <= 128 and secrets.compare_digest(access.key_hash, hashlib.sha256(key.encode()).hexdigest())
    ):
        raise HTTPException(403, "Enter this project's access key to open the workspace.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Issue or rotate a Wally project access key.")
    parser.add_argument("app_id")
    parser.add_argument("--rotate", action="store_true", help="Revoke an existing key and issue a new one.")
    args = parser.parse_args()
    with SessionLocal.begin() as db:
        app = db.scalar(select(App).where(App.id == args.app_id).with_for_update())
        if app is None:
            parser.error("Choose an existing Wally project.")
        if db.get(ProjectAccess, args.app_id) and not args.rotate:
            parser.error("This project already has a key. Use --rotate to revoke it and issue a new one.")
        key = issue_project_key(db, app.id)
    print(key)


if __name__ == "__main__":
    main()
