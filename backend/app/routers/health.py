from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text

from app.services.auth_service import requires
from app.database import get_db

router = APIRouter()


@router.get("/health")
@requires("anonymous")
async def health_check(db: AsyncSession = Depends(get_db)):
    try:
        await db.execute(text("SELECT 1"))
        return {
            "status": "ok",
            "database": "healthy",
            "service": "发票管理系统",
        }
    except Exception as e:
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "database": f"unhealthy: {str(e)}",
                "service": "发票管理系统",
            },
        )
