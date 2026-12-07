"""横切鉴权与角色可见性（AccessControl 组件，ADR-006）。

首版以轻量请求头模拟身份，不接真实 IdP（生产上线前必须替换，见 decisions.md Q20）：
- 请求头 `X-Subject-Id`：调用主体标识（会员为其 memberId；系统/店员/运营为其账号）。
- 请求头 `X-Role`：角色，取值 member / clerk / operator / system。

可见性规则（FR8.2、AC2.1.2/2.2.3/7.1.2）：
- member：仅能访问本人（subject == 查询的 memberId），否则 403。
- clerk：可按任意 memberId 查询，但响应中的 memberId 脱敏（返回脱敏摘要）。
- system：上游订单系统，用于累积/退货等机器对接端点。
- operator：运营，用于倍率配置（本 Unit 无写配置端点）。

日志脱敏（US7.2 / NFR2.2）：统一用 `mask_member_id` 输出，不打印明文 memberId。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import Header, HTTPException, status

logger = logging.getLogger("loyalty")

VALID_ROLES = {"member", "clerk", "operator", "system"}


@dataclass(frozen=True)
class Principal:
    """已鉴权的调用主体。"""

    subject_id: str
    role: str


def mask_member_id(member_id: str | None) -> str:
    """脱敏 memberId：保留首字符与末两位，中间以 *** 代替。

    用于店员查询响应与所有日志输出，避免泄露完整标识（US7.2）。
    """
    if not member_id:
        return "***"
    if len(member_id) <= 3:
        return member_id[0] + "***"
    return f"{member_id[0]}***{member_id[-2:]}"


def get_principal(
    x_subject_id: str | None = Header(default=None),
    x_role: str | None = Header(default=None),
) -> Principal:
    """FastAPI 依赖：强制鉴权并解析主体与角色。

    缺少任一鉴权头 → 401；角色非法 → 403（AC7.1.1）。
    """
    if not x_subject_id or not x_role:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未鉴权：缺少 X-Subject-Id 或 X-Role 请求头",
        )
    role = x_role.strip().lower()
    if role not in VALID_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"非法角色：{role}",
        )
    return Principal(subject_id=x_subject_id.strip(), role=role)


def authorize_accrual(principal: Principal) -> None:
    """累积/退货类端点仅允许上游系统角色调用（FR8）。"""
    if principal.role != "system":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅上游系统（system 角色）可推送消费事件",
        )


def authorize_redeem(principal: Principal, member_id: str) -> None:
    """兑换端点：仅会员本人可兑换自己的积分（FR8.2、AC7.1.2）。"""
    if principal.role != "member":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅会员（member 角色）可兑换积分",
        )
    if principal.subject_id != member_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="会员仅能为本人兑换积分",
        )


def authorize_read(principal: Principal, member_id: str) -> bool:
    """查询类端点的可见性校验。

    返回是否需要对响应中的 memberId 脱敏：
    - member：仅本人，越权 403，不脱敏。
    - clerk：任意 memberId，返回脱敏摘要（返回 True）。
    - 其他角色（operator/system）：无查询权限，403。
    """
    if principal.role == "member":
        if principal.subject_id != member_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="会员仅能访问本人数据",
            )
        return False
    if principal.role == "clerk":
        return True
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="该角色无权查询积分数据",
    )
