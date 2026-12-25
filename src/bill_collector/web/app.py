"""Puts the web application together and describes the server that runs it."""

import mimetypes
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import APIRouter, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from bill_collector.config import Settings
from bill_collector.connectors.registry import Registry
from bill_collector.runner import Runner
from bill_collector.scheduler import Scheduler
from bill_collector.storage.repo import Repo
from bill_collector.vault import Vault
from bill_collector.web import auth, pages, signin_pages
from bill_collector.web.auth import SIGNED_IN, Auth, SignInRequiredError, ask_to_sign_in
from bill_collector.web.connections import LimitedConnection
from bill_collector.web.rendering import Cookies, Renderer
from bill_collector.web.shield import STATIC_PATH, Shield
from bill_collector.web.signin import SignIns

# Seconds. The scheduler gives running checks as long, and both together must fit into the
# 30 seconds after which compose.yaml has the application killed.
_STOP_WAIT = 10

health = APIRouter()


@dataclass(frozen=True, slots=True)
class Services:
    """What the pages work with. The caller starts and stops the scheduler."""

    repo: Repo
    vault: Vault
    registry: Registry
    runner: Runner
    scheduler: Scheduler
    clock: Callable[[], datetime]
    # From new_setup_token; the caller shows it to the owner.
    setup_token: str | None = field(default=None, repr=False)
    # Seconds that pass evenly, for waits that live in memory only.
    monotonic: Callable[[], float] = time.monotonic


@health.get("/healthz")
async def healthz() -> dict[str, str]:
    """Whether the application answers; nothing else, because anyone may ask."""
    return {"status": "ok"}


def _handle_errors(app: FastAPI, renderer: Renderer) -> None:
    """Answer every expected failure with a page that repeats nothing of the request."""

    async def refused(request: Request, error: Exception) -> Response:
        if isinstance(error, HTTPException):
            return renderer.error(request, error.status_code, error.headers)
        return renderer.error(request, 422)

    async def signed_out(request: Request, error: Exception) -> Response:
        return ask_to_sign_in(request)

    app.add_exception_handler(HTTPException, refused)
    app.add_exception_handler(RequestValidationError, refused)
    app.add_exception_handler(SignInRequiredError, signed_out)


def create_app(settings: Settings, services: Services, *, describe: bool = False) -> FastAPI:
    """The web application. Starts nothing and prints nothing.

    With ``describe``, ``app.openapi()`` covers the pages, for security scans. The
    description is not served either way.
    """
    app = FastAPI(
        title="Bill Collector",
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        # A redirect would be built from the request's own idea of our address.
        redirect_slashes=False,
        # With certain optional packages installed, an environment variable alone would make
        # FastAPI send error messages elsewhere. Nothing here uses its telemetry.
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
            "auto_configure": False,
        },
    )
    cookies = Cookies(secure=settings.public_url.startswith("https://"))
    renderer = Renderer(cookies)
    app.state.settings = settings
    app.state.services = services
    app.state.cookies = cookies
    app.state.renderer = renderer
    app.state.auth = Auth(services.repo, services.clock, services.setup_token)
    app.state.signins = SignIns(
        services.repo,
        services.vault,
        services.runner,
        services.scheduler,
        services.clock,
        services.monotonic,
    )

    for router in (health, auth.public):
        app.include_router(router, include_in_schema=describe)
    for router in (pages.router, signin_pages.router, auth.private):
        app.include_router(router, dependencies=SIGNED_IN, include_in_schema=describe)

    # Windows takes types from its registry, where a wrong one would disable the file.
    mimetypes.add_type("text/css", ".css")
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("image/svg+xml", ".svg")
    folder = Path(__file__).parent / "static"
    app.mount(STATIC_PATH.rstrip("/"), StaticFiles(directory=folder), name="static")

    _handle_errors(app, renderer)
    app.add_middleware(Shield, settings=settings, error_page=renderer.error)
    return app


def server_config(app: FastAPI, settings: Settings) -> uvicorn.Config:
    """How to serve the application. Call :func:`configure_logging` first."""
    return uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        http=LimitedConnection,
        log_config=None,
        access_log=False,
        server_header=False,
        # The application decides itself which proxies to believe.
        proxy_headers=False,
        ws="none",
        # A request may take longer, but must not hold up the end of the application.
        timeout_graceful_shutdown=_STOP_WAIT,
    )
