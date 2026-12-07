"""数据访问层：SQLite 连接与表结构（ADR-002）。

- 默认使用内存库（`:memory:`），可通过环境变量 `LOYALTY_DB_PATH` 指向单文件持久化库。
- 全局维护单一连接（`check_same_thread=False`），配合 `_WRITE_LOCK` 串行化写入，
  保证 "余额 = Σ流水 = Σ批次剩余量" 不变量在同一事务内成立（NFR4.2）。
- `reset_db()` 供测试在每个用例前重建干净的表结构。

本模块是 U1 为后续 Unit（兑换/过期/退货回收/倍率）预留的共用基座：
表结构一次性覆盖所有 Unit 需要的实体，但 U1 只写入 account / ledger_entry /
point_lot / order_accrual 四类数据。
"""
from __future__ import annotations

import os
import sqlite3
import threading

# 写入串行化锁：SQLite 单写入者，服务层所有写操作都在该锁内完成。
_WRITE_LOCK = threading.RLock()

_CONN: sqlite3.Connection | None = None


def _db_path() -> str:
    return os.environ.get("LOYALTY_DB_PATH", ":memory:")


# 表结构（SQL DDL）。幂等键 order_id 以主键/唯一约束兜底（ADR-005）。
_SCHEMA = """
CREATE TABLE IF NOT EXISTS account (
    member_id   TEXT PRIMARY KEY,
    balance     INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger_entry (
    ledger_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id      TEXT NOT NULL,
    type           TEXT NOT NULL CHECK (type IN ('accrue','redeem','expire','reverse')),
    points         INTEGER NOT NULL,
    balance_after  INTEGER NOT NULL,
    ref_id         TEXT,
    occurred_at    TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_member ON ledger_entry (member_id, occurred_at DESC, ledger_id DESC);

CREATE TABLE IF NOT EXISTS point_lot (
    lot_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id         TEXT NOT NULL,
    source_order_id   TEXT,
    source_ledger_id  INTEGER,
    original_points   INTEGER NOT NULL,
    remaining_points  INTEGER NOT NULL CHECK (remaining_points >= 0),
    earned_at         TEXT NOT NULL,
    expire_at         TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','exhausted','expired'))
);
CREATE INDEX IF NOT EXISTS idx_lot_fifo ON point_lot (member_id, status, expire_at, earned_at, lot_id);

-- OrderAccrual：订单维度的幂等与退货关联记录（AccrualService 拥有，ADR-005）。
CREATE TABLE IF NOT EXISTS order_accrual (
    order_id       TEXT PRIMARY KEY,
    member_id      TEXT NOT NULL,
    amount         TEXT NOT NULL,
    rate_applied   TEXT NOT NULL,
    points_earned  INTEGER NOT NULL,
    ledger_id      INTEGER NOT NULL,
    expire_at      TEXT NOT NULL,
    occurred_at    TEXT NOT NULL,
    created_at     TEXT NOT NULL
);

-- Redemption：兑换记录（RedemptionService 拥有，U2）。
-- 幂等键为 (member_id, request_id) 联合唯一（ADR-005，Q12=A）：request_id 由调用方提供、
-- 仅在同一会员内保证唯一，不同会员可复用相同 request_id 而互不影响（修复 Review#1：
-- 原先 request_id 全局唯一会让会员 B 用会员 A 的 requestId 命中 A 的兑换结果）。
-- 缺省（request_id 为空）去重按 (member_id, coupon_id) 短窗，由服务层判断。
CREATE TABLE IF NOT EXISTS redemption (
    redemption_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id      TEXT NOT NULL,
    coupon_id      TEXT NOT NULL,
    points_spent   INTEGER NOT NULL,
    request_id     TEXT,
    status         TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('pending','confirmed')),
    ledger_id      INTEGER,
    created_at     TEXT NOT NULL,
    UNIQUE (member_id, request_id)
);
CREATE INDEX IF NOT EXISTS idx_redemption_dedup ON redemption (member_id, coupon_id, created_at DESC);
"""


def init_db(conn: sqlite3.Connection) -> None:
    """在给定连接上建表（若不存在）。"""
    conn.executescript(_SCHEMA)
    conn.commit()


def get_conn() -> sqlite3.Connection:
    """返回全局单一连接，首次调用时创建并建表。"""
    global _CONN
    if _CONN is None:
        conn = sqlite3.connect(_db_path(), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        init_db(conn)
        _CONN = conn
    return _CONN


def reset_db() -> None:
    """清空并重建所有表，供测试在每个用例前调用，保证互不干扰。"""
    conn = get_conn()
    with _WRITE_LOCK:
        conn.executescript(
            """
            DROP TABLE IF EXISTS account;
            DROP TABLE IF EXISTS ledger_entry;
            DROP TABLE IF EXISTS point_lot;
            DROP TABLE IF EXISTS order_accrual;
            DROP TABLE IF EXISTS redemption;
            """
        )
        init_db(conn)
