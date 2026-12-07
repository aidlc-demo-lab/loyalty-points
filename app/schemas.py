"""API 输入/输出模型（Pydantic）。

输入校验失败由 FastAPI 统一返回 422（AC1.1.5：amount 非负、必填字段齐全）。
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field


class AccrueRequest(BaseModel):
    """POST /points/accrue 入参。"""

    memberId: str = Field(min_length=1, description="会员标识")
    orderId: str = Field(min_length=1, description="订单标识，幂等键")
    # amount 为消费金额，必须为正；负数/缺失由校验拒绝（AC1.1.5）。
    amount: Decimal = Field(gt=0, description="消费金额，必须 > 0")
    occurredAt: datetime = Field(description="消费发生时间（ISO 8601）")


class AccrueResponse(BaseModel):
    pointsEarned: int
    balance: int
    ledgerId: int
    expireAt: datetime


class RedeemRequest(BaseModel):
    """POST /points/redeem 入参（U2）。"""

    memberId: str = Field(min_length=1, description="会员标识")
    couponId: str = Field(min_length=1, description="优惠券标识，所需积分由券目录提供")
    # 幂等键，可选；缺省时按 (memberId, couponId) 短时间窗口去重（Q12=A）。
    requestId: str | None = Field(default=None, min_length=1, description="幂等键，可选")


class RedeemResponse(BaseModel):
    redemptionId: int
    pointsSpent: int
    balance: int


class BalanceResponse(BaseModel):
    memberId: str
    balance: int


class LedgerItem(BaseModel):
    ledgerId: int
    type: str
    points: int
    balanceAfter: int
    refId: str | None
    occurredAt: datetime


class LedgerResponse(BaseModel):
    memberId: str
    items: list[LedgerItem]
    limit: int
    offset: int
    count: int
