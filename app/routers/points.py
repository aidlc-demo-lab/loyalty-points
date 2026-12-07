"""积分端点（U1）：累积、查询余额、查询流水。

所有端点经 `get_principal` 强制鉴权（AC7.1.1）。查询端点按角色做可见性校验与脱敏
（AC2.1.2/2.2.3）。累积为上游系统端点（system 角色）。

边界：本 Unit 不含兑换/过期/回收/倍率写入端点。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.schemas import (
    AccrueRequest,
    AccrueResponse,
    BalanceResponse,
    LedgerItem,
    LedgerResponse,
    RedeemRequest,
    RedeemResponse,
)
from app.security import (
    Principal,
    authorize_accrual,
    authorize_read,
    authorize_redeem,
    get_principal,
    mask_member_id,
)
from app.services import points as svc

router = APIRouter(prefix="/points", tags=["points"])

DEFAULT_PAGE_SIZE = 50  # 默认单页上限（Unit 要求 ≤ 50）


@router.post("/accrue", response_model=AccrueResponse, status_code=status.HTTP_201_CREATED)
def accrue(
    req: AccrueRequest,
    response: Response,
    principal: Principal = Depends(get_principal),
):
    """POST /points/accrue —— 推送消费事件累积积分。

    覆盖 US1.1 / AC1.1.1–AC1.1.5、US7.1。首次累积返回 201，幂等命中返回 200。
    """
    authorize_accrual(principal)
    result = svc.accrue(req.memberId, req.orderId, req.amount, req.occurredAt)
    # 幂等命中（同一 orderId 重复推送）返回 200，首次累积返回 201。
    response.status_code = (
        status.HTTP_200_OK if result["idempotent"] else status.HTTP_201_CREATED
    )
    return AccrueResponse(
        pointsEarned=result["pointsEarned"],
        balance=result["balance"],
        ledgerId=result["ledgerId"],
        expireAt=result["expireAt"],
    )


@router.post("/redeem", response_model=RedeemResponse, status_code=status.HTTP_201_CREATED)
def redeem(
    req: RedeemRequest,
    response: Response,
    principal: Principal = Depends(get_principal),
):
    """POST /points/redeem —— 会员用积分兑换优惠券。

    覆盖 US3.1 / AC3.1.1–AC3.1.5、US7.1。首次兑换返回 201，幂等命中返回 200；
    余额不足返回 400『积分不足』，券不存在返回 404。
    """
    authorize_redeem(principal, req.memberId)
    try:
        result = svc.redeem(req.memberId, req.couponId, req.requestId)
    except svc.RedemptionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    # 幂等命中（重复提交）返回 200，首次兑换返回 201。
    response.status_code = (
        status.HTTP_200_OK if result["idempotent"] else status.HTTP_201_CREATED
    )
    return RedeemResponse(
        redemptionId=result["redemptionId"],
        pointsSpent=result["pointsSpent"],
        balance=result["balance"],
    )


@router.get("/balance", response_model=BalanceResponse)
def get_balance(
    memberId: str = Query(min_length=1),
    principal: Principal = Depends(get_principal),
):
    """GET /points/balance —— 查询积分余额。

    覆盖 US2.1 / AC2.1.1–AC2.1.2、US7.1/US7.2。店员查询时 memberId 脱敏。
    """
    mask = authorize_read(principal, memberId)
    balance = svc.get_balance(memberId)  # 账户不存在视为 0，且 ≥ 0（AC2.1.1）
    display_member = mask_member_id(memberId) if mask else memberId
    return BalanceResponse(memberId=display_member, balance=balance)


@router.get("/ledger", response_model=LedgerResponse)
def get_ledger(
    memberId: str = Query(min_length=1),
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=DEFAULT_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
    principal: Principal = Depends(get_principal),
):
    """GET /points/ledger —— 分页倒序查询积分流水。

    覆盖 US2.2 / AC2.2.1–AC2.2.3、US7.1/US7.2。流水项仅含积分相关字段（脱敏摘要），
    店员查询时响应 memberId 脱敏。
    """
    mask = authorize_read(principal, memberId)
    items, total = svc.query_ledger(memberId, limit, offset)
    display_member = mask_member_id(memberId) if mask else memberId
    return LedgerResponse(
        memberId=display_member,
        items=[LedgerItem(**it) for it in items],
        limit=limit,
        offset=offset,
        count=total,
    )
