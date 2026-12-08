import asyncio
import json
import logging
from dataclasses import dataclass
from time import monotonic
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select

from app.api.schemas import GenerateRequest, GenerationResponse, ValidationResponse
from app.build.project_source import latest_app_version
from app.database import SessionLocal
from app.generation.orchestrator import GenerationOrchestrator, GenerationRequest as GenRequest
from app.generation.requirements import ClarificationRequest, ClarificationResponse, ProjectRequirements, clarify_requirements
from app.generation.styles import STYLES
from app.models.app_models import App, AppVersion

router = APIRouter(prefix="/api/generation", tags=["generation"])
logger = logging.getLogger("uvicorn.error")
GENERATION_TIMEOUT_SECONDS = 600
RESULT_TTL_SECONDS = 900
MAX_GENERATION_JOBS = 64


class GenerationJobResponse(BaseModel):
    status: Literal["running", "completed"]
    result: GenerationResponse | None = None


@dataclass
class GenerationJob:
    result: GenerationResponse | None = None
    finished_at: float | None = None

    def response(self) -> GenerationJobResponse:
        return GenerationJobResponse(
            status="running" if self.result is None else "completed",
            result=self.result,
        )


jobs: dict[UUID, GenerationJob] = {}
job_tasks: set[asyncio.Task[None]] = set()


@router.get("/styles")
def list_styles() -> list[dict]:
    return list(STYLES.values())


@router.post("/clarify", response_model=ClarificationResponse)
async def clarify(request: ClarificationRequest) -> ClarificationResponse:
    project = None
    if request.app_id:
        with SessionLocal() as db:
            app = db.get(App, request.app_id)
            base = latest_app_version(db, request.app_id)
            if app is None or base is None:
                raise HTTPException(status_code=404, detail="App workspace not found.")
            if base.id != request.base_version_id:
                raise HTTPException(status_code=409, detail="This app has a newer version. Review it and try again.")
            requirements = ProjectRequirements.model_validate((base.generation_metadata or {}).get("requirements", {}))
            recent = db.scalars(
                select(AppVersion.prompt).where(AppVersion.app_id == app.id, AppVersion.version_number > 1)
                .order_by(AppVersion.version_number.desc()).limit(5)
            )
            project = {
                "original_request": app.original_prompt,
                "requirements": requirements.model_dump(mode="json"),
                "recent_changes": list(recent),
            }
    return await clarify_requirements(request, project)


def to_generation_response(result) -> GenerationResponse:
    """Convert an orchestrator result into the API response schema."""
    validation = None
    if result.validation_result is not None:
        v = result.validation_result
        validation = ValidationResponse(
            is_valid=v.is_valid,
            errors=v.errors,
            warnings=v.warnings,
            component_name=v.component_name,
        )
    return GenerationResponse(
        success=result.success,
        generated_code=result.generated_code,
        validation=validation,
        attempts=result.attempts,
        errors=result.errors,
    )


@router.post("/generate", response_model=GenerationResponse)
async def generate_code(request: GenerateRequest):
    """Generate Flutter code from prompt."""
    orchestrator = GenerationOrchestrator()
    gen_request = GenRequest(
        prompt=request.prompt,
        provider=request.provider,
        api_key=request.api_key,
        requirements=request.requirements,
    )
    result = await orchestrator.generate(gen_request)
    return to_generation_response(result)


def expire_generation_jobs() -> None:
    cutoff = monotonic() - RESULT_TTL_SECONDS
    for job_id, job in list(jobs.items()):
        if job.finished_at is not None and job.finished_at < cutoff:
            del jobs[job_id]


async def run_generation_job(job_id: UUID, job: GenerationJob, request: GenerateRequest) -> None:
    logger.info("Generation job %s started", job_id)
    try:
        async with asyncio.timeout(GENERATION_TIMEOUT_SECONDS):
            job.result = await generate_code(request)
    except TimeoutError:
        job.result = GenerationResponse(
            success=False, generated_code=None, validation=None, attempts=0,
            errors=["Generation took longer than 10 minutes. Try a shorter prompt or another provider."],
        )
    except Exception as error:
        logger.error("Generation job %s failed (%s)", job_id, type(error).__name__)
        job.result = GenerationResponse(
            success=False, generated_code=None, validation=None, attempts=0,
            errors=["Wally could not finish the generation job. Check the backend terminal."],
        )
    finally:
        job.finished_at = monotonic()
    logger.info("Generation job %s completed (success=%s)", job_id, job.result.success)


@router.put("/jobs/{job_id}", response_model=GenerationJobResponse)
async def submit_generation_job(job_id: UUID, request: GenerateRequest) -> GenerationJobResponse:
    """Start a generation job once, even if the submission is retried."""
    expire_generation_jobs()
    if existing := jobs.get(job_id):
        return existing.response()
    if len(jobs) >= MAX_GENERATION_JOBS:
        completed = ((job.finished_at, key) for key, job in jobs.items() if job.finished_at is not None)
        oldest = min(completed, default=None)
        if oldest is None:
            raise HTTPException(status_code=429, detail="Wally is handling too many generation jobs. Try again shortly.")
        del jobs[oldest[1]]

    job = GenerationJob()
    jobs[job_id] = job
    task = asyncio.create_task(run_generation_job(job_id, job, request))
    job_tasks.add(task)
    task.add_done_callback(job_tasks.discard)
    return job.response()


@router.get("/jobs/{job_id}", response_model=GenerationJobResponse)
async def get_generation_job(job_id: UUID) -> GenerationJobResponse:
    expire_generation_jobs()
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Generation job is no longer available. Submit the prompt again.")
    return job.response()


@router.post("/stream")
async def generate_stream(request: GenerateRequest):
    """Stream generation output."""
    orchestrator = GenerationOrchestrator()
    gen_request = GenRequest(
        prompt=request.prompt,
        provider=request.provider,
        api_key=request.api_key,
        requirements=request.requirements,
    )

    async def event_stream():
        async for chunk in orchestrator.generate_stream(gen_request):
            yield f"data: {json.dumps({'chunk': chunk})}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")
