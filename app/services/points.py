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
from datetime import datetime
from decimal import Decimal

from app.db import _WRITE_LOCK, get_conn
from app.security import mask_member_id

logger = logging.getLogger("loyalty")

DEFAULT_RATE = Decimal("1.0")
EXPIRY_MONTHS = 12


class AccrualError(Exception):
    """累积相关的业务错误（如字段非法），由路由转换为 HTTP 错误。"""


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
) -> dict:
    """统一的 FIFO 批次消耗原语（BR1.6），供兑换/过期/退货回收等后续 Unit 复用。

    按 expireAt 升序（同到期按 earnedAt、lotId）扣减各批次 remainingPoints，
    最多扣减到可用余额为止；委托账户减额并写一条带符号（负）流水。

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
            conn.commit()
        except Exception:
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
