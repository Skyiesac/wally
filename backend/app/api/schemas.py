from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime
from app.generation.requirements import ProjectRequirements


# Request schemas
class GenerateRequest(BaseModel):
    prompt: str = Field(..., min_length=10, max_length=2000)
    provider: str = Field(default="openai")
    api_key: str = Field(..., min_length=10)
    user_id: str
    requirements: ProjectRequirements = Field(default_factory=ProjectRequirements)


class CreateAppRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: str = Field(default="")
    prompt: str
    generated_code: str
    original_generated_code: str | None = None
    component_name: str
    user_id: str
    requirements: ProjectRequirements = Field(default_factory=ProjectRequirements)


class RefineAppRequest(BaseModel):
    refinement_prompt: str = Field(..., min_length=1, max_length=2000)
    provider: str = Field(default="openai")
    api_key: str
    save: bool = True


class SaveAppSourceRequest(BaseModel):
    base_source: str
    generated_code: str
    prompt: str = Field(min_length=1, max_length=2000)


class BuildRequest(BaseModel):
    app_id: str
    user_id: str
    version: str = Field(default="1.0.0")
    provider: Optional[str] = None
    api_key: Optional[str] = None
    project_version_id: str | None = None


# Response schemas
class ValidationResponse(BaseModel):
    is_valid: bool
    errors: List[str]
    warnings: List[str]
    component_name: Optional[str]


class GenerationResponse(BaseModel):
    success: bool
    generated_code: Optional[str]
    validation: Optional[ValidationResponse]
    attempts: int
    errors: List[str]


class AppResponse(BaseModel):
    project_key: str | None = None
    id: str
    name: str
    description: str | None
    original_prompt: str
    package_name: str
    created_at: datetime

    class Config:
        from_attributes = True


class BuildResponse(BaseModel):
    id: str
    app_id: str
    status: str
    version: str
    build_number: int
    queued_at: datetime
    apk_url: Optional[str] = None

    class Config:
        from_attributes = True
