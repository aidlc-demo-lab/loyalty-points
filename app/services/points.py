"""积分领域服务（U1）。

包含三个设计组件的实现，供本 Unit 的端点以及后续 Unit 复用：
- PointsAccount（账户/余额，守"余额不为负"不变量）。
- PointsLedger（逐笔流水 + 到期批次 PointLot + 统一 FIFO 消耗原语 + 流水查询）。
- AccrualService（累积编排：幂等、算分、建户、写流水/批次、存订单累积记录）。

默认倍率 1.0（只读）。倍率写入端点属 U5，本 Unit 仅读取默认值（ADR 对应 Q5=A）。
业务规则编号（功能设计 3.1）：
- BR1.1 累积积分 = floor(amount × rate)，rate 默认 1.0。
- BR1.2 每笔累积建一个 PointLot，expireAt = occurredAt + 12 个月（AC1.1.4）。
- BR1.3 orderId 幂等：重复推送不重复累积，返回首次结果（AC1.1.3）。
- BR1.4 账户不存在时自动建户，余额从 0 起算（AC1.1.2）。
- BR1.5 余额 = Σ流水points = Σ批次remainingPoints，且恒 ≥ 0（不变量）。
- BR1.6 FIFO：扣减按 expireAt 升序（同到期按 earnedAt、lotId）优先消耗最早到期批次。
"""
from __future__ import annotations

import calendar
import logging
import math
import sqlite3
from datetime import datetime, timedelta
from decimal import Decimal

from app.coupon_catalog import get_required_points
from app.db import _WRITE_LOCK, get_conn
from app.security import mask_member_id

logger = logging.getLogger("loyalty")

DEFAULT_RATE = Decimal("1.0")
EXPIRY_MONTHS = 12

# 兑换缺省幂等去重窗口（秒）：未传 requestId 时，短窗内同 (memberId, couponId)
# 的重复提交视为同一次兑换，不重复扣分（ADR-005，Q12=A）。
REDEEM_DEDUP_WINDOW_SECONDS = 60


class AccrualError(Exception):
    """累积相关的业务错误（如字段非法），由路由转换为 HTTP 错误。"""


class RedemptionError(Exception):
    """兑换相关的业务错误，携带 HTTP 状态码与中文信息，由路由转换为 HTTP 错误。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def add_months(dt: datetime, months: int) -> datetime:
    """返回 dt 之后 months 个月的时间；跨月末按目标月最大天数裁剪（如 2/29→2/28）。"""
    month_index = dt.month - 1 + months
    year = dt.year + month_index // 12
    month = month_index % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


# --------------------------------------------------------------------------
# PointsAccount：账户与余额
# --------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now().isoformat()


def get_balance(member_id: str) -> int:
    """读取会员余额；账户不存在视为 0（BR1.4）。"""
    conn = get_conn()
    row = conn.execute(
        "SELECT balance FROM account WHERE member_id = ?", (member_id,)
    ).fetchone()
    return int(row["balance"]) if row else 0


def _ensure_account(conn: sqlite3.Connection, member_id: str) -> None:
    """账户不存在则自动建户，余额从 0 起算（BR1.4 / AC1.1.2）。"""
    now = _now_iso()
    conn.execute(
        "INSERT OR IGNORE INTO account (member_id, balance, created_at, updated_at) "
        "VALUES (?, 0, ?, ?)",
        (member_id, now, now),
    )


def _adjust_balance(conn: sqlite3.Connection, member_id: str, delta: int) -> int:
    """按 delta 调整余额并返回调整后余额；结果为负则抛错（BR1.5，余额下界 0）。"""
    current = conn.execute(
        "SELECT balance FROM account WHERE member_id = ?", (member_id,)
    ).fetchone()["balance"]
    new_balance = int(current) + delta
    if new_balance < 0:
        raise AccrualError("余额不足，操作将导致负余额")
    conn.execute(
        "UPDATE account SET balance = ?, updated_at = ? WHERE member_id = ?",
        (new_balance, _now_iso(), member_id),
    )
    return new_balance


# --------------------------------------------------------------------------
# PointsLedger：流水 + 到期批次 + FIFO 消耗原语 + 查询
# --------------------------------------------------------------------------

def _write_ledger(
    conn: sqlite3.Connection,
    member_id: str,
    entry_type: str,
    points: int,
    balance_after: int,
    ref_id: str | None,
    occurred_at: str,
) -> int:
    """写一条流水，返回自增 ledgerId（FR3.2，points 带符号）。"""
    cur = conn.execute(
        "INSERT INTO ledger_entry "
        "(member_id, type, points, balance_after, ref_id, occurred_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (member_id, entry_type, points, balance_after, ref_id, occurred_at, _now_iso()),
    )
    return int(cur.lastrowid)


def consume_fifo(
    member_id: str,
    points: int,
    entry_type: str,
    ref_id: str | None,
    occurred_at: datetime | None = None,
    commit: bool = True,
) -> dict:
    """统一的 FIFO 批次消耗原语（BR1.6），供兑换/过期/退货回收等后续 Unit 复用。

    按 expireAt 升序（同到期按 earnedAt、lotId）扣减各批次 remainingPoints，
    最多扣减到可用余额为止；委托账户减额并写一条带符号（负）流水。

    `commit`（默认 True）为 True 时本原语在成功后自行提交、失败时回滚；为 False 时
    既不提交也不回滚，由调用方在同一事务内统一提交/回滚（修复 Review#2：使兑换的
    "建记录 → 扣分 → 确认" 保持原子性，避免扣分先于确认被提交而无法回滚）。

    返回 {"consumed": 实际扣减, "shortfall": 欠扣, "balance": 扣减后余额,
          "ledgerId": 流水号或 None}。扣减量为 0 时不写流水、ledgerId 为 None。
    """
    if points <= 0:
        raise AccrualError("消耗积分数必须为正")
    occurred = (occurred_at or datetime.now()).isoformat()
    conn = get_conn()
    with _WRITE_LOCK:
        try:
            lots = conn.execute(
                "SELECT lot_id, remaining_points FROM point_lot "
                "WHERE member_id = ? AND status = 'active' AND remaining_points > 0 "
                "ORDER BY expire_at ASC, earned_at ASC, lot_id ASC",
                (member_id,),
            ).fetchall()

            remaining_to_consume = points
            consumed = 0
            for lot in lots:
                if remaining_to_consume <= 0:
                    break
                take = min(int(lot["remaining_points"]), remaining_to_consume)
                new_remaining = int(lot["remaining_points"]) - take
                new_status = "exhausted" if new_remaining == 0 else "active"
                conn.execute(
                    "UPDATE point_lot SET remaining_points = ?, status = ? WHERE lot_id = ?",
                    (new_remaining, new_status, lot["lot_id"]),
                )
                consumed += take
                remaining_to_consume -= take

            ledger_id: int | None = None
            balance = get_balance(member_id)
            if consumed > 0:
                balance = _adjust_balance(conn, member_id, -consumed)
                ledger_id = _write_ledger(
                    conn, member_id, entry_type, -consumed, balance, ref_id, occurred
                )
            if commit:
                conn.commit()
        except Exception:
            # commit=False 时由调用方统一回滚；此处回滚是幂等的（二次回滚为 no-op），
            # 仍回滚以保证原语自身异常不残留半成品状态。
            conn.rollback()
            raise
    logger.info(
        "FIFO 消耗 member=%s type=%s 请求=%d 实扣=%d",
        mask_member_id(member_id), entry_type, points, consumed,
    )
    return {
        "consumed": consumed,
        "shortfall": points - consumed,
        "balance": balance,
        "ledgerId": ledger_id,
    }


def query_ledger(member_id: str, limit: int, offset: int) -> tuple[list[dict], int]:
    """按 memberId 分页倒序查询流水（AC2.2.1/2.2.2）。

    返回 (当前页流水项列表, 总条数)。按 occurredAt 倒序，同一时间按 ledgerId 倒序。
    """
    conn = get_conn()
    total = conn.execute(
        "SELECT COUNT(*) AS c FROM ledger_entry WHERE member_id = ?", (member_id,)
    ).fetchone()["c"]
    rows = conn.execute(
        "SELECT ledger_id, type, points, balance_after, ref_id, occurred_at "
        "FROM ledger_entry WHERE member_id = ? "
        "ORDER BY occurred_at DESC, ledger_id DESC LIMIT ? OFFSET ?",
        (member_id, limit, offset),
    ).fetchall()
    items = [
        {
            "ledgerId": int(r["ledger_id"]),
            "type": r["type"],
            "points": int(r["points"]),
            "balanceAfter": int(r["balance_after"]),
            "refId": r["ref_id"],
            "occurredAt": r["occurred_at"],
        }
        for r in rows
    ]
    return items, int(total)


# --------------------------------------------------------------------------
# AccrualService：累积编排
# --------------------------------------------------------------------------

def _rate() -> Decimal:
    """当前积分倍率。本 Unit 只读默认值 1.0；U5 落地可配置倍率后替换此处读取。"""
    return DEFAULT_RATE


def accrue(member_id: str, order_id: str, amount: Decimal, occurred_at: datetime) -> dict:
    """累积积分（BR1.1–BR1.5 / AC1.1.*）。

    返回 {"pointsEarned", "balance", "ledgerId", "expireAt", "idempotent"}。
    同一 orderId 重复推送时返回首次结果且 idempotent=True。
    """
    conn = get_conn()
    with _WRITE_LOCK:
        # BR1.3 幂等：orderId 已存在则返回首次结果。
        existing = conn.execute(
            "SELECT member_id, points_earned, ledger_id, expire_at FROM order_accrual "
            "WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if existing is not None:
            first_balance = conn.execute(
                "SELECT balance_after FROM ledger_entry WHERE ledger_id = ?",
                (existing["ledger_id"],),
            ).fetchone()["balance_after"]
            logger.info(
                "累积幂等命中 member=%s order=%s", mask_member_id(member_id), order_id
            )
            return {
                "pointsEarned": int(existing["points_earned"]),
                "balance": int(first_balance),
                "ledgerId": int(existing["ledger_id"]),
                "expireAt": existing["expire_at"],
                "idempotent": True,
            }

        rate = _rate()
        points = math.floor(amount * rate)  # BR1.1
        expire_at = add_months(occurred_at, EXPIRY_MONTHS)  # BR1.2
        occurred_iso = occurred_at.isoformat()
        expire_iso = expire_at.isoformat()
        try:
            _ensure_account(conn, member_id)  # BR1.4
            balance = _adjust_balance(conn, member_id, points)
            ledger_id = _write_ledger(
                conn, member_id, "accrue", points, balance, order_id, occurred_iso
            )
            # BR1.2 为本笔累积建到期批次。
            conn.execute(
                "INSERT INTO point_lot "
                "(member_id, source_order_id, source_ledger_id, original_points, "
                " remaining_points, earned_at, expire_at, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'active')",
                (member_id, order_id, ledger_id, points, points, occurred_iso, expire_iso),
            )
            # 存订单累积记录：幂等键 + 供 U4 退货回收关联原累积。
            conn.execute(
                "INSERT INTO order_accrual "
                "(order_id, member_id, amount, rate_applied, points_earned, ledger_id, "
                " expire_at, occurred_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (order_id, member_id, str(amount), str(rate), points, ledger_id,
                 expire_iso, occurred_iso, _now_iso()),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    logger.info(
        "累积成功 member=%s order=%s points=%d balance=%d",
        mask_member_id(member_id), order_id, points, balance,
    )
    return {
        "pointsEarned": points,
        "balance": balance,
        "ledgerId": ledger_id,
        "expireAt": expire_iso,
        "idempotent": False,
    }


# --------------------------------------------------------------------------
# RedemptionService：兑换编排（U2）
# --------------------------------------------------------------------------
# 业务规则（功能设计 3.1）：
# - BR2.1 所需积分由券目录按 couponId 提供；券不存在则拒绝（不扣减、不记录）。
# - BR2.2 可用余额 < 所需积分 → 拒绝并返回『积分不足』，不扣减、不生成记录（AC3.1.2）。
# - BR2.3 余额充足 → 走 U1 的 consume_fifo 原语按最早到期批次扣分，写 redeem 流水
#         （points 负、带 balanceAfter），生成 Redemption 记录（AC3.1.1/3.1.3）。
# - BR2.4 幂等：以 requestId 为幂等键，缺省时按 (memberId, couponId) 短窗去重，
#         重复提交返回首次结果、不重复扣分（AC3.1.4）。
# - BR2.5 仅生成兑换记录/券标识，不做券发放与核销（AC3.1.5）。
# - 约束：扣分必须走 U1 统一 FIFO 原语，禁止自行实现扣减；余额不为负。


def _redemption_to_result(row: sqlite3.Row, idempotent: bool) -> dict:
    """把 redemption 行转为对外结果，balance 取当前余额。"""
    return {
        "redemptionId": int(row["redemption_id"]),
        "pointsSpent": int(row["points_spent"]),
        "balance": get_balance(row["member_id"]),
        "couponId": row["coupon_id"],
        "status": row["status"],
        "idempotent": idempotent,
    }


def _find_existing_redemption(
    conn: sqlite3.Connection, member_id: str, coupon_id: str, request_id: str | None
) -> sqlite3.Row | None:
    """查找可复用的既有兑换记录（BR2.4 幂等）。

    - 传了 requestId：按 (memberId, requestId) 精确匹配（跨时间有效）。幂等键按会员隔离，
      不同会员即使传入相同 requestId 也互不命中（修复 Review#1）。
    - 未传 requestId：短时间窗口内同 (memberId, couponId) 的最近一条视为重复提交。
    """
    if request_id:
        return conn.execute(
            "SELECT * FROM redemption WHERE member_id = ? AND request_id = ?",
            (member_id, request_id),
        ).fetchone()
    cutoff = (datetime.now() - timedelta(seconds=REDEEM_DEDUP_WINDOW_SECONDS)).isoformat()
    return conn.execute(
        "SELECT * FROM redemption WHERE member_id = ? AND coupon_id = ? "
        "AND created_at >= ? ORDER BY redemption_id DESC LIMIT 1",
        (member_id, coupon_id, cutoff),
    ).fetchone()


def _confirm_redemption(
    conn: sqlite3.Connection, redemption_id: int, ledger_id: int | None
) -> None:
    """确认兑换：把 pending 记录置为 confirmed 并关联流水号。

    单独成函数便于测试注入故障，以验证"确认步骤失败时整笔事务回滚、积分不被扣减"
    （Review#2 的原子性测试）。
    """
    conn.execute(
        "UPDATE redemption SET status = 'confirmed', ledger_id = ? "
        "WHERE redemption_id = ?",
        (ledger_id, redemption_id),
    )


def redeem(member_id: str, coupon_id: str, request_id: str | None = None) -> dict:
    """积分兑换优惠券（BR2.1–BR2.5 / AC3.1.*）。

    返回 {"redemptionId", "pointsSpent", "balance", "couponId", "status", "idempotent"}。
    余额不足抛 RedemptionError('积分不足', 400)；券不存在抛 RedemptionError(404)。

    原子性（Review#2）：建兑换记录 → 调 FIFO 扣分（commit=False）→ 确认，三步在同一
    事务内一次性提交；任一步失败则整笔回滚，积分不会被扣减、不留半成品记录。
    """
    required = get_required_points(coupon_id)  # BR2.1
    if required is None:
        raise RedemptionError(f"优惠券不存在：{coupon_id}", 404)

    conn = get_conn()
    with _WRITE_LOCK:
        # BR2.4 幂等命中：直接返回首次结果，不重复扣分。
        existing = _find_existing_redemption(conn, member_id, coupon_id, request_id)
        if existing is not None:
            logger.info(
                "兑换幂等命中 member=%s coupon=%s", mask_member_id(member_id), coupon_id
            )
            return _redemption_to_result(existing, idempotent=True)

        # BR2.2 余额校验：不足则拒绝，此前未做任何写入，故不扣减、不生成记录。
        if get_balance(member_id) < required:
            logger.info(
                "兑换被拒（积分不足）member=%s coupon=%s 需=%d",
                mask_member_id(member_id), coupon_id, required,
            )
            raise RedemptionError("积分不足", 400)

        try:
            # 先建兑换记录（pending），用 redemptionId 作为流水 refId 关联。
            now = _now_iso()
            cur = conn.execute(
                "INSERT INTO redemption "
                "(member_id, coupon_id, points_spent, request_id, status, created_at) "
                "VALUES (?, ?, ?, ?, 'pending', ?)",
                (member_id, coupon_id, required, request_id, now),
            )
            redemption_id = int(cur.lastrowid)

            # BR2.3 扣分走 U1 统一 FIFO 原语；commit=False 让扣分与建记录、确认共用同一事务，
            # 由本函数在三步都成功后统一提交（_WRITE_LOCK 为可重入锁，可嵌套）。
            result = consume_fifo(
                member_id, required, "redeem", ref_id=str(redemption_id), commit=False
            )
            # 余额已在上面校验充足，FIFO 必然足额扣减。
            if result["consumed"] != required:
                raise RedemptionError("扣分异常：可用批次不足以覆盖所需积分", 500)

            _confirm_redemption(conn, redemption_id, result["ledgerId"])
            # 建记录 → 扣分 → 确认 一次性提交，保证原子性。
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    logger.info(
        "兑换成功 member=%s coupon=%s redemption=%d pointsSpent=%d balance=%d",
        mask_member_id(member_id), coupon_id, redemption_id, required, result["balance"],
    )
    return {
        "redemptionId": redemption_id,
        "pointsSpent": required,
        "balance": result["balance"],
        "couponId": coupon_id,
        "status": "confirmed",
        "idempotent": False,
    }


def get_redemption(redemption_id: int) -> dict | None:
    """读取一条兑换记录（测试/对账用），无则返回 None。"""
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM redemption WHERE redemption_id = ?", (redemption_id,)
    ).fetchone()
    if row is None:
        return None
    return {
        "redemptionId": int(row["redemption_id"]),
        "memberId": row["member_id"],
        "couponId": row["coupon_id"],
        "pointsSpent": int(row["points_spent"]),
        "requestId": row["request_id"],
        "status": row["status"],
        "ledgerId": row["ledger_id"],
    }


# --------------------------------------------------------------------------
# 不变量校验（测试与对账用）
# --------------------------------------------------------------------------

def check_invariants(member_id: str) -> None:
    """断言 余额 = Σ流水points = Σ批次remainingPoints 且 ≥ 0（BR1.5）。"""
    conn = get_conn()
    balance = get_balance(member_id)
    ledger_sum = conn.execute(
        "SELECT COALESCE(SUM(points), 0) AS s FROM ledger_entry WHERE member_id = ?",
        (member_id,),
    ).fetchone()["s"]
    lot_sum = conn.execute(
        "SELECT COALESCE(SUM(remaining_points), 0) AS s FROM point_lot WHERE member_id = ?",
        (member_id,),
    ).fetchone()["s"]
    assert balance >= 0, f"余额为负: {balance}"
    assert balance == ledger_sum, f"余额({balance}) != 流水净额({ledger_sum})"
    assert balance == lot_sum, f"余额({balance}) != 批次剩余量({lot_sum})"
