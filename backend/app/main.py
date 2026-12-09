import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.dialects.postgresql import insert

from .api.routes import app_edits, apps, assets, builds, generation, previews, project_exports, websocket
from .config import settings
from .database import Base, engine
from .models import User
from .websocket.manager import relay_build_events


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    if settings.ENVIRONMENT == "development":
        with engine.begin() as connection:
            connection.execute(
                insert(User)
                .values(id="user-demo-001", email="demo@wally.invalid")
                .on_conflict_do_nothing(index_elements=[User.id])
            )
    if not settings.use_build_worker:
        yield
        return

    relay = asyncio.create_task(relay_build_events())
    try:
        yield
    finally:
        relay.cancel()
        with suppress(asyncio.CancelledError):
            await relay


app = FastAPI(title="Backend API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.CORS_ORIGINS.split(",") if o.strip()],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(generation.router)
app.include_router(apps.router)
app.include_router(app_edits.router)
app.include_router(assets.router)
app.include_router(project_exports.router)
app.include_router(builds.router)
app.include_router(previews.router)
app.include_router(websocket.router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/")
def root() -> dict[str, str]:
    return {"message": "Backend API", "version": "1.0.0"}
