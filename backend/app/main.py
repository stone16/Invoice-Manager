from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from slowapi.errors import RateLimitExceeded

from app.config import get_settings
from app.routers import health, invoices, reimbursement_sets, settings as settings_router
from app.rate_limit import limiter

settings = get_settings()

app = FastAPI(
    title="发票管理系统",
    description="Invoice Manager API - 发票上传、解析、管理系统",
    version="1.0.0",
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

# CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://localhost:15173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(health.router, prefix="/api", tags=["Health"])
app.include_router(invoices.router, prefix="/api/invoices", tags=["Invoices"])
app.include_router(
    reimbursement_sets.router,
    prefix="/api/reimbursement-sets",
    tags=["Reimbursement Sets"],
)
app.include_router(settings_router.router, prefix="/api/settings", tags=["Settings"])


@app.on_event("startup")
async def startup():
    from app.database import engine, Base
    from app.models import reimbursement_set as _reimbursement_set  # noqa: F401
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


def mount_spa(target_app: FastAPI, static_dir: Path) -> None:
    """Mount built SPA static assets and catch-all fallback on target_app."""
    resolved_static_dir = static_dir.resolve()
    assets_dir = resolved_static_dir / "assets"
    if assets_dir.is_dir():
        target_app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @target_app.get("/{full_path:path}", include_in_schema=False)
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
    async def root():
        return {"message": "发票管理系统 API", "version": "1.0.0"}
