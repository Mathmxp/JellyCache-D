"""JellyCache-D dashboard and first-run settings."""

import hmac
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from core.config import JellycacheError, Settings, media_writes_enabled, server_url
from core.file_operations import Journal
from core.system_utils import format_bytes
from core.jellyfin_api import WINDOW, Jellyfin
from web.services.scheduler_service import INTERVAL_HOURS, Service

WEB = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=WEB / "templates")
templates.env.filters["filesize"] = format_bytes
PAGES = {"/": "Dashboard", "/cache": "Cached files", "/settings": "Settings", "/logs": "Logs"}
SUBTITLES = {"Dashboard": "Jellyfin cache overview", "Cached files": "Episodes managed on your NVMe pool",
             "Logs": "Latest worker output", "Settings": "Single-user Continue Watching caching"}
basic = HTTPBasic(realm="JellyCache-D")


def create_app(directory=None):
    service = Service(Path(directory or os.environ.get("JELLYCACHE_CONFIG_DIR", "/config")))
    csrf = secrets.token_urlsafe(32)

    @asynccontextmanager
    async def lifespan(app):
        if not os.environ.get("JELLYCACHE_PASSWORD"):
            raise RuntimeError("Set JELLYCACHE_PASSWORD for the dashboard's admin account")
        service.start()
        try:
            yield
        finally:
            service.stop()

    app = FastAPI(title="JellyCache-D", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service = service
    app.mount("/static", StaticFiles(directory=WEB / "static"), name="static")

    @app.middleware("http")
    async def privacy_headers(request, call_next):
        response = await call_next(request)
        response.headers.update({
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; object-src 'none'; frame-ancestors 'none'; "
                                       "base-uri 'none'; form-action 'self'",
        })
        return response

    def authenticate(credentials: HTTPBasicCredentials = Depends(basic)):
        password = os.environ.get("JELLYCACHE_PASSWORD", "")
        if not (password and credentials.username == "admin"
                and hmac.compare_digest(credentials.password.encode(), password.encode())):
            raise HTTPException(401, "Invalid dashboard credentials", headers={"WWW-Authenticate": 'Basic realm="JellyCache-D"'})

    def check_form(token: str = Form(), user=Depends(authenticate)):
        if not secrets.compare_digest(token.encode(), csrf.encode()):
            raise HTTPException(403, "Refresh the dashboard and try again")

    @app.get("/api/health")
    def health():
        # Expose only coarse health. File paths and errors require authentication.
        if service.last_report().get("failures", 0) >= 2:
            raise HTTPException(503, "Repeated worker failures")
        return {"status": "ok"}

    def render(request, title, template):
        state = service.snapshot()
        config = {}
        entries = {}
        error = None
        try:
            config = service.settings()
            if config:
                entries = Journal(Settings.from_dict(config)).entries
        except (ValueError, KeyError, TypeError, OSError, JellycacheError) as exc:
            error = str(exc)
        cached = [entry for entry in entries.values() if entry["phase"] == "cached"]
        return templates.TemplateResponse(request=request, name=template, context={
            "title": title, "subtitle": SUBTITLES[title], "pages": PAGES, "window": WINDOW,
            "cached_count": len(cached), "cached_size": sum(e["source"][1] for e in cached),
            "writable": media_writes_enabled(), "state": state, "config": config, "entries": entries, "error": error, "token": csrf,
            "interval_hours": INTERVAL_HOURS, "has_key": bool(os.environ.get("JELLYFIN_API_KEY")),
        })

    def dashboard(request: Request):
        return render(request, PAGES[request.url.path], "dashboard.html")

    for path in PAGES:
        app.add_api_route(path, dashboard, response_class=HTMLResponse, dependencies=[Depends(authenticate)])

    @app.get("/status", response_class=HTMLResponse, dependencies=[Depends(authenticate)])
    def status(request: Request, view: str = "Dashboard"):
        if view not in ("Dashboard", "Cached files", "Logs"):
            raise HTTPException(404)
        return render(request, view, "partials/status.html")

    @app.post("/settings", dependencies=[Depends(check_form)])
    def settings(jellyfin_url: str = Form(), jellyfin_user_id: str = Form(""),
                 jellyfin_username: str = Form(""),
                 jellyfin_media_root: str = Form(), share_root: str = Form(),
                 pool_root: str = Form(), min_free_gib: int = Form(),
                 scheduled_apply: bool = Form(False)):
        try:
            url = server_url(jellyfin_url)
            username = jellyfin_username.strip()
            if username:
                api = Jellyfin(url, os.environ.get("JELLYFIN_API_KEY"))
                jellyfin_user_id, username = api.resolve_username(username)
            data = dict(jellyfin_url=url, jellyfin_user_id=jellyfin_user_id.strip(),
                        jellyfin_media_root=jellyfin_media_root, share_root=share_root, pool_root=pool_root,
                        min_free_gib=min_free_gib, state_dir=str(service.directory / "state"),
                        scheduled_apply=scheduled_apply)
            if username:
                data["jellyfin_username"] = username
            service.save(data)
        except (ValueError, OSError, JellycacheError, KeyError, TypeError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse("/", 303)

    @app.post("/run/{action}", dependencies=[Depends(check_form)])
    def run(action: str):
        if action not in {"preview", "apply", "restore"}:
            raise HTTPException(404)
        try:
            if not service.run(action):
                raise HTTPException(409, "A run is already active")
        except (ValueError, KeyError, TypeError, JellycacheError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse("/", 303)

    return app


app = create_app()
