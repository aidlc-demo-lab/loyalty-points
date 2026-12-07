"""优惠券目录（外部系统）桩实现 —— U2 RedemptionService 的扩展点。

券的发放与核销不在本积分系统内（AC3.1.5、decisions.md Q4=A）；本系统只需
从券目录按 couponId 读取"兑换该券所需积分数"。首版以静态映射桩实现，
后续可替换为对真实优惠券目录系统的调用，而不改动 RedemptionService。
"""
from __future__ import annotations

# couponId -> 兑换所需积分数。首版静态映射（桩）。
_CATALOG: dict[str, int] = {
    "COUPON-10": 100,
    "COUPON-20": 200,
    "COUPON-50": 500,
}


def get_required_points(coupon_id: str) -> int | None:
    """返回兑换 coupon_id 所需的积分数；券目录中不存在该券时返回 None。"""
    return _CATALOG.get(coupon_id)
