"""The HTTP API and the page. uvicorn starts it with the factory `app.main:build`."""

import base64
import hashlib
import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.types import Message, Receive, Scope, Send

from app.errors import MESSAGES, DownloadError
from app.jobs import Job, JobManager, JobRunning
from app.logs import configure_logging
from app.middleware import GuardMiddleware, error_response
from app.settings import ConfigError, Settings, load_settings
from app.storage import LocalFileStore
from app.urls import normalize_url
from app.ytdlp import Format, Quality

_PAGE = Path(__file__).parent / "static" / "index.html"
_MAX_URL_LENGTH = 4096
_BAD_INPUT = f"This request is not valid. A link can have up to {_MAX_URL_LENGTH} characters."


class NewJob(BaseModel):
    url: Annotated[str, Field(max_length=_MAX_URL_LENGTH)]
    format: Format
    quality: Quality = "best"


class JobFile(FileResponse):
    """Turns the plain text errors of FileResponse into the same errors as everywhere else."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_file(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] >= 400:
                size = Headers(raw=message["headers"]).get("content-range")
                headers = {"Content-Range": size} if size else None
                raise HTTPException(message["status"], headers=headers)
            await send(message)

        try:
            await super().__call__(scope, receive, send_file)
        except RuntimeError:
            # Not checked in advance, because the file can expire at any moment before it is open.
            if os.path.exists(self.path):
                raise
            raise HTTPException(404) from None


def create_app(settings: Settings, manager: JobManager) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        manager.shutdown()

    page = _PAGE.read_text(encoding="utf-8")
    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.add_middleware(
        GuardMiddleware,
        allowed_principal_id=settings.allowed_principal_id,
        content_policy=_content_policy(page),
    )

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> Response:
        return error_response(exc.status_code, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def bad_input(_: Request, exc: RequestValidationError) -> Response:
        return JSONResponse({"code": "invalid_request", "message": _BAD_INPUT}, 422)

    @app.exception_handler(DownloadError)
    async def refused_url(_: Request, exc: DownloadError) -> Response:
        return JSONResponse({"code": exc.code, "message": exc.message}, 422)

    @app.exception_handler(JobRunning)
    async def job_running(_: Request, exc: JobRunning) -> Response:
        message = "Another download is still running."
        return JSONResponse({"code": "job_running", "message": message, "id": exc.job_id}, 409)

    @app.get("/")
    def index() -> HTMLResponse:
        return HTMLResponse(page)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # Not async: start and cancel wait until old processes and files are gone.
    @app.post("/jobs", status_code=202)
    def start_job(new: NewJob, request: Request) -> dict:
        # FastAPI also takes types such as application/x+json.
        content_type = request.headers.get("content-type", "").split(";")[0]
        if content_type.strip().lower() != "application/json":
            raise RequestValidationError([])
        return _job_json(manager.start(normalize_url(new.url), new.format, new.quality))

    @app.get("/jobs/{job_id}")
    def show_job(job_id: str) -> dict:
        return _job_json(_find(manager, job_id))

    @app.delete("/jobs/{job_id}", status_code=204)
    def delete_job(job_id: str) -> None:
        if not manager.cancel(job_id):
            raise HTTPException(404)

    @app.get("/jobs/{job_id}/image")
    def job_image(job_id: str) -> Response:
        image = _find(manager, job_id).image
        if image is None:
            raise HTTPException(404)
        return Response(image, media_type="image/jpeg")

    @app.get("/jobs/{job_id}/file")
    def job_file(job_id: str) -> Response:
        job = _find(manager, job_id)
        if job.path is None:
            message = "The file is not ready."
            return JSONResponse({"code": "not_ready", "message": message}, 409)
        return JobFile(
            job.path, media_type="application/octet-stream", filename=_valid_text(job.path.name)
        )

    return app


def _find(manager: JobManager, job_id: str) -> Job:
    if job := manager.get(job_id):
        return job
    raise HTTPException(404)


def _job_json(job: Job) -> dict:
    return {
        "id": job.id,
        "state": job.state,
        "percent": job.percent,
        "title": job.title and _valid_text(job.title),
        "file_name": job.path and _valid_text(job.path.name),
        "resolution": job.resolution,
        "size": job.size,
        "duration": job.duration,
        "has_image": job.image is not None,
        "error": job.error and {"code": job.error, "message": MESSAGES[job.error]},
    }


def _valid_text(text: str) -> str:
    # Sites can send half of an emoji, which cannot be written as UTF-8.
    return text.encode("utf-8", "replace").decode()


def _content_policy(page: str) -> str:
    def digest(tag: str) -> str:
        (text,) = re.findall(rf"<{tag}>(.*?)</{tag}>", page, re.DOTALL)
        return base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()

    return "; ".join(
        [
            "default-src 'none'",
            f"script-src 'sha256-{digest('script')}'",
            f"style-src 'sha256-{digest('style')}'",
            "connect-src 'self'",
            "img-src 'self'",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        ]
    )


def build() -> FastAPI:
    configure_logging(sys.stderr)
    try:
        settings = load_settings(os.environ)
    except ConfigError as exc:
        sys.exit(f"Configuration error: {exc}")
    return create_app(settings, JobManager(settings, LocalFileStore(settings.data_dir)))
