import json
import logging
import shutil
from pathlib import Path
from time import time
from typing import Literal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, SecretStr

from app.build import live_preview
from app.build.visual_preview import MANIFEST, MAPPING_VERSION, editor_manifest
from app.build.template_manager import FLUTTER_TEMPLATE_DIR, ProjectConfig, TemplateManager
from app.config import settings
from app.tasks.build_tasks import PREVIEW_ROOT, render_preview, stage_preview
from app.validation.validators import validate_dart_code

router = APIRouter(prefix="/api/previews", tags=["previews"])
logger = logging.getLogger(__name__)
PREVIEW_PENDING_TIMEOUT = 300
ASSET_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Content-Security-Policy": "sandbox allow-scripts; object-src 'none'; form-action 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
}


class PreviewRequest(BaseModel):
    app_name: str = Field(min_length=1, max_length=100)
    generated_code: str
    provider: Literal["openai", "anthropic", "gemini"] | None = None
    api_key: SecretStr | None = None


class PreviewStatus(BaseModel):
    status: Literal["pending", "ready", "unavailable"]
    message: str | None = None
    text_ranges: list["TextRange"] | None = None
    generated_code: str | None = None
    can_retry: bool = True
    visual_widgets: dict | None = None
    visual_map_needs_refresh: bool = False
    live: bool = False


class TextRange(BaseModel):
    start: int
    end: int
    value: str


@router.post("", status_code=202)
def create_preview(request: PreviewRequest, background_tasks: BackgroundTasks) -> dict[str, str]:
    validation = validate_dart_code(request.generated_code)
    if not validation.is_valid or validation.component_name is None:
        raise HTTPException(
            status_code=422, detail="Wally found an issue in the generated app. Try a different request in chat."
        )

    preview_id = str(uuid4())
    project = Path("/tmp/builds") / preview_id
    preview = PREVIEW_ROOT / preview_id
    config = ProjectConfig(
        app_name=request.app_name,
        package_name=TemplateManager.sanitize_package_name(preview_id),
        description="",
        generated_code=request.generated_code,
        component_name=validation.component_name,
        version="1.0.0",
        build_number=1,
    )
    try:
        stage_preview(preview_id)
        TemplateManager(FLUTTER_TEMPLATE_DIR).prepare_project(config, str(project))
        (project / ".wally-source").write_text(request.generated_code)
        repair_options = {
            "ai_provider": request.provider,
            "ai_api_key": request.api_key.get_secret_value() if request.api_key else None,
        }
        if settings.use_build_worker:
            render_preview.apply_async(args=(preview_id,), kwargs=repair_options, kwargsrepr="<redacted>", retry=False)
        else:
            background_tasks.add_task(render_preview.run, preview_id, **repair_options)
    except Exception:
        shutil.rmtree(preview, ignore_errors=True)
        shutil.rmtree(project, ignore_errors=True)
        logger.exception("Could not stage Flutter preview %s", preview_id)
        raise HTTPException(
            status_code=503, detail="Wally couldn’t start the preview. Try again in a moment."
        ) from None
    return {"id": preview_id}


@router.get("/{preview_id}", response_model=PreviewStatus)
def get_preview(preview_id: UUID) -> PreviewStatus:
    preview = PREVIEW_ROOT / str(preview_id)
    web = preview / "web"
    live = live_preview.live_available(preview)
    if (web / "index.html").is_file() or live:
        reviewed = preview / "reviewed.dart"
        generated_code = reviewed.read_text() if reviewed.is_file() else None
        try:
            text_ranges = json.loads((web / "wally-text-ranges.json").read_text())
        except (OSError, ValueError):
            text_ranges = None
        widgets = editor_manifest(web / MANIFEST)
        needs_refresh = bool(widgets) and next(iter(widgets.values())).get("mappingVersion") != MAPPING_VERSION
        return PreviewStatus(
            status="ready", text_ranges=text_ranges, generated_code=generated_code, visual_widgets=widgets,
            visual_map_needs_refresh=needs_refresh, live=live,
        )
    if (preview / live_preview.META).is_file():
        return PreviewStatus(status="unavailable", message="The live preview session ended.")
    failure = preview / "failure"
    if failure.is_file():
        reason = failure.read_text()
        if reason == "code":
            return PreviewStatus(
                status="unavailable",
                message="Wally couldn’t fix an issue in the generated app. Try a different request in chat.",
                can_retry=False,
            )
        if reason == "timeout":
            return PreviewStatus(status="unavailable", message="The preview took too long to build. Try again.")
        if reason == "service":
            return PreviewStatus(
                status="unavailable", message="Wally couldn’t build the browser preview. Try again in a moment."
            )
    try:
        rendering = preview / "rendering"
        if rendering.is_file() and time() - rendering.stat().st_mtime < settings.BUILD_TIMEOUT:
            message = "Fixing a problem in the generated app…" if (preview / "repairing").is_file() else None
            return PreviewStatus(status="pending", message=message)
        if time() - preview.stat().st_mtime < PREVIEW_PENDING_TIMEOUT:
            return PreviewStatus(status="pending", message="Waiting for the preview to start…")
    except FileNotFoundError:
        return PreviewStatus(status="unavailable")
    return PreviewStatus(
        status="unavailable",
        message="The preview service didn’t respond in time. Try again.",
    )


@router.get("/{preview_id}/{asset:path}")
def get_preview_asset(preview_id: UUID, asset: str, request: Request) -> Response:
    preview = PREVIEW_ROOT / str(preview_id)
    socket_path = live_preview.live_socket(preview)
    if socket_path and live_preview.safe_asset(asset):
        try:
            with httpx.Client(transport=httpx.HTTPTransport(uds=str(socket_path)), timeout=15) as client:
                upstream = client.get(httpx.URL("http://flutter").copy_with(path=f"/{asset}", query=request.url.query.encode()))
        except httpx.RequestError:
            raise HTTPException(status_code=503, detail="The live preview session ended.") from None
        return Response(
            upstream.content, status_code=upstream.status_code, media_type=upstream.headers.get("content-type"),
            headers={**ASSET_HEADERS, "Cache-Control": "no-store"},
        )
    web = (preview / "web").resolve()
    path = (web / asset).resolve()
    if not path.is_relative_to(web) or not path.is_file():
        raise HTTPException(status_code=404, detail="Flutter preview asset not found.")
    return FileResponse(path, headers=ASSET_HEADERS)
