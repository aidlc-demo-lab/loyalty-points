"""会员积分系统 API 入口。

当前只是骨架：仅提供健康检查。各 Unit（积分累积 / 兑换 / 查询……）的接口
由 AI 在 AI-DLC Construction 阶段生成，并通过代码 PR 合并进来。
"""
from fastapi import FastAPI

from app.routers.points import router as points_router

app = FastAPI(title="会员积分系统", version="0.1.0")

app.include_router(points_router)


@app.get("/health")
def health() -> dict:
    """健康检查：部署冒烟测试与监控使用。"""
    return {"status": "ok", "service": "loyalty-points"}
