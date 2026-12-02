"""物流承运商招标调度服务 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8000
健康检查：GET /api/health
"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.dispatch_feature import router as feature_router
from app.departure_feature import router as departure_router
from app.intake import router as intake_router
from app.config import settings
from app.routers import ROUTERS
from app.services.departure_verify import DepartureVerifyError
from app.store import store

app = FastAPI(title="物流承运商招标调度服务", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(DepartureVerifyError)
async def departure_verify_error_handler(_request: Request, exc: DepartureVerifyError) -> JSONResponse:
    """发车核验领域规则冲突：统一输出 code/message/details，状态码由领域给出。"""
    return JSONResponse(
        status_code=exc.status,
        content={"detail": {"code": exc.code, "message": str(exc), **exc.details}},
    )

@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪。"""
    return {"ok": True, "app": settings.app_name, "modules": len(store.module_names())}


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return store.overview()


# 资源路由含 /api/{module}，必须放在 health / overview 之后注册，
# 否则固定路径会被动态路径抢先匹配。
app.include_router(feature_router)
app.include_router(departure_router)
app.include_router(intake_router)
for module in ROUTERS:
    app.include_router(module.router)
