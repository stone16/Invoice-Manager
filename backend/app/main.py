import asyncio
import logging
from pathlib import Path
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.datastructures import MutableHeaders
from fastapi.staticfiles import StaticFiles
from slowapi.errors import RateLimitExceeded
from sqlalchemy import delete, select

from app.config import get_settings
from app.database import async_session_maker, init_db
from app.models.oidc import OidcLoginAttempt
from app.models.user import AuthState, User, UserSession
from app.routers import auth, health, ingestion, invoices, oidc, reimbursement_sets, settings as settings_router, users
from app.rate_limit import limiter

from app.services.auth_service import auth_enabled, enforce_policy, public_origin, requires
from app.services.oidc_config import OidcConfigError, fetch_discovery, validate_oidc_settings

logger = logging.getLogger(__name__)

app = FastAPI(
    title="发票管理系统",
    description="Invoice Manager API - 发票上传、解析、管理系统",
    version="1.0.0",
    dependencies=[Depends(enforce_policy)],
)

# Add rate limiter to app state
app.state.limiter = limiter

# Custom rate limit exceeded handler with Chinese message
@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={"detail": f"请求过于频繁，请稍后再试。限制: {exc.detail}"}
    )

@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    path = request.url.path
    if path.startswith(("/api/ingestion", "/api/auth/", "/api/users", "/api/settings/llm/")):
        # Validation errors can otherwise echo complete credential-bearing input.
        return JSONResponse(status_code=422, content={"detail": "请求字段无效"})
    return await request_validation_exception_handler(request, exc)


class AccessMiddleware:
    def __init__(self, app):
        self.app = app
        self.legacy = CORSMiddleware(
            app,
            allow_origins=["http://localhost:3000", "http://localhost:15173"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_response(message):
            if message["type"] == "http.response.start" and scope["path"].startswith("/api/"):
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        handler = self.app if scope["app"].state.login_on_startup else self.legacy
        await handler(scope, receive, send_response)


app.state.login_on_startup = False
app.add_middleware(AccessMiddleware)
app.state.oidc_provider = None

# Include routers
app.include_router(ingestion.router, prefix="/api/ingestion", tags=["History"])
app.include_router(auth.router, prefix="/api/auth", tags=["Authentication"])
app.include_router(oidc.router, prefix=oidc.PREFIX, tags=["Authentication"])
app.include_router(users.router, prefix="/api/users", tags=["Users"])
app.include_router(health.router, prefix="/api", tags=["Health"])
app.include_router(invoices.router, prefix="/api/invoices", tags=["Invoices"])
app.include_router(
    reimbursement_sets.router,
    prefix="/api/reimbursement-sets",
    tags=["Reimbursement Sets"],
)
app.include_router(settings_router.router, prefix="/api/settings", tags=["Settings"])


def history_access_filter(record):
    # Do not forward even malformed paths, query strings or workspace identifiers.
    if isinstance(record.args, tuple) and len(record.args) == 5:
        _, method, target, version, status = record.args
        if isinstance(target, str) and target.startswith("/api/ingestion"):
            record.args = ("-", method, "/api/ingestion", version, status)
    return True


@app.on_event("startup")
async def startup():
    app.state.history_slot = asyncio.Semaphore(1)
    access_log = logging.getLogger("uvicorn.access")
    access_log.addFilter(oidc.callback_log_filter)
    access_log.addFilter(history_access_filter)
    logging.getLogger("authlib").setLevel(logging.WARNING)
    app.state.oidc_provider = None
    settings = get_settings()
    discovery_url = validate_oidc_settings(settings)
    await init_db()
    async with async_session_maker() as db:
        app.state.login_on_startup = await auth_enabled(db)
        if app.state.login_on_startup:
            public_origin()
        if discovery_url is None:
            await db.execute(select(AuthState.id).where(AuthState.id == 1).with_for_update())
            await db.execute(delete(OidcLoginAttempt))
            await db.execute(delete(UserSession).where(
                UserSession.user_id.in_(select(User.id).where(User.oidc_issuer.is_not(None)))
            ))
            await db.commit()
    if discovery_url is not None:
        try:
            metadata = await fetch_discovery(settings, discovery_url)
            app.state.oidc_provider = oidc.make_provider(settings, metadata)
        except OidcConfigError as exc:
            # A provider outage or invalid metadata must leave local access available.
            logger.warning("OIDC unavailable: %s", exc)


def mount_spa(target_app: FastAPI, static_dir: Path) -> None:
    """Mount built SPA static assets and catch-all fallback on target_app."""
    resolved_static_dir = static_dir.resolve()
    assets_dir = resolved_static_dir / "assets"
    if assets_dir.is_dir():
        target_app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @target_app.get("/{full_path:path}", include_in_schema=False)
    @requires("anonymous")
    async def serve_spa(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")
        if full_path:
            try:
                candidate = (resolved_static_dir / full_path).resolve()
                is_safe_file = (
                    resolved_static_dir in candidate.parents
                    and candidate.is_file()
                )
            except (ValueError, OSError):
                raise HTTPException(status_code=404, detail="Not Found")
            if is_safe_file:
                return FileResponse(candidate)
        return FileResponse(resolved_static_dir / "index.html")


STATIC_DIR = (Path(__file__).resolve().parent.parent / "static").resolve()

if STATIC_DIR.is_dir():
    mount_spa(app, STATIC_DIR)
else:
    @app.get("/")
    @requires("anonymous")
    async def root():
        return {"message": "发票管理系统 API", "version": "1.0.0"}
