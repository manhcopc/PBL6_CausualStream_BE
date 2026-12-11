import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.auth import router as auth_router
from app.api.v1.routes import router
from app.api.v1.streaming import router as streaming_router
from app.api.v1.video import router as video_router
from app.core.config import get_settings
from app.core.errors import AppError, app_error_handler
from app.services.session_reconciliation import reconciliation_loop
from app.services.video_worker import video_worker

settings = get_settings()
logging.basicConfig(level=settings.log_level.upper())


@asynccontextmanager
async def lifespan(_: FastAPI):
    tasks = [
        asyncio.create_task(reconciliation_loop(settings)),
        asyncio.create_task(video_worker(settings)),
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(
    title="CausalStream Backend Service",
    version="0.1.0",
    description="Public REST API for CausalStream sessions, caption history, and AI service status.",
    lifespan=lifespan,
)
app.add_exception_handler(AppError, app_error_handler)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(router)
app.include_router(auth_router)
app.include_router(streaming_router)
app.include_router(video_router)
