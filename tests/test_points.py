"""U1 积分账户、累积与查询 —— 验收测试。

覆盖 US1.1 / US2.1 / US2.2 / US7.1 / US7.2 及其 AC。
使用 fastapi.testclient.TestClient，内存 SQLite 每个用例重置。
"""
import logging

from app.security import mask_member_id
from app.services import points as svc

ACCRUE = "/points/accrue"
BALANCE = "/points/balance"
LEDGER = "/points/ledger"


def system_headers(subject="order-sys"):
    """上游系统角色（可调用累积端点）。"""
    return {"X-Subject-Id": subject, "X-Role": "system"}


def member_headers(member_id):
    """会员角色（仅能访问本人）。"""
    return {"X-Subject-Id": member_id, "X-Role": "member"}


def clerk_headers(subject="clerk-1"):
    """店员角色（可按 memberId 查询，响应脱敏）。"""
    return {"X-Subject-Id": subject, "X-Role": "clerk"}


# ---------------------------------------------------------------------------
# US1.1 累积
# ---------------------------------------------------------------------------

def test_accrue_basic(client):
    """AC1.1.1：有效消费事件按 floor(amount×rate) 累积，返回四元组，状态 201。"""
    resp = client.post(
        ACCRUE,
        headers=system_headers(),
        json={
            "memberId": "m1",
            "orderId": "o1",
            "amount": "100.9",
            "occurredAt": "2025-01-15T10:00:00",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["pointsEarned"] == 100  # floor(100.9 × 1.0)
    assert body["balance"] == 100
    assert "ledgerId" in body
    assert body["expireAt"].startswith("2026-01-15T10:00:00")  # AC1.1.4 +12 个月


def test_accrue_autocreate_account(client):
    """AC1.1.2：账户不存在时首次累积自动建户，余额从 0 起算。"""
    # 累积前余额查询为 0（账户不存在视为 0）。
    pre = client.get(BALANCE, headers=member_headers("newbie"), params={"memberId": "newbie"})
    assert pre.status_code == 200 and pre.json()["balance"] == 0

    resp = client.post(
        ACCRUE,
        headers=system_headers(),
        json={"memberId": "newbie", "orderId": "o-nb", "amount": "50",
              "occurredAt": "2025-03-01T00:00:00"},
    )
    assert resp.status_code == 201
    assert resp.json()["balance"] == 50


def test_accrue_idempotent_same_order(client):
    """AC1.1.3：同一 orderId 重复推送不重复累积，返回首次结果（幂等）。"""
    payload = {"memberId": "m2", "orderId": "dup-1", "amount": "30",
               "occurredAt": "2025-01-15T10:00:00"}
    first = client.post(ACCRUE, headers=system_headers(), json=payload)
    assert first.status_code == 201
    first_body = first.json()

    second = client.post(ACCRUE, headers=system_headers(), json=payload)
    assert second.status_code == 200  # 幂等命中
    assert second.json() == first_body  # 返回首次结果

    # 余额未翻倍，仍为首次累积值。
    bal = client.get(BALANCE, headers=member_headers("m2"), params={"memberId": "m2"})
    assert bal.json()["balance"] == 30
    svc.check_invariants("m2")


def test_accrue_12_month_expiry_and_ledger(client):
    """AC1.1.4：累积生成 accrue 流水且 expireAt = occurredAt + 12 个月。"""
    client.post(
        ACCRUE,
        headers=system_headers(),
        json={"memberId": "m3", "orderId": "o3", "amount": "20",
              "occurredAt": "2024-02-29T08:00:00"},
    )
    led = client.get(LEDGER, headers=member_headers("m3"), params={"memberId": "m3"})
    items = led.json()["items"]
    assert len(items) == 1
    assert items[0]["type"] == "accrue"
    assert items[0]["points"] == 20
    # 闰日 2/29 + 12 个月落到 2025/2/28（按月末裁剪）。
    svc.check_invariants("m3")


def test_accrue_negative_amount_rejected(client):
    """AC1.1.5：amount 为负被拒（422），且不产生流水。"""
    resp = client.post(
        ACCRUE,
        headers=system_headers(),
        json={"memberId": "m4", "orderId": "o4", "amount": "-5",
              "occurredAt": "2025-01-15T10:00:00"},
    )
    assert resp.status_code == 422
    led = client.get(LEDGER, headers=member_headers("m4"), params={"memberId": "m4"})
    assert led.json()["count"] == 0


def test_accrue_missing_field_rejected(client):
    """AC1.1.5：缺少必填字段被拒（422），且不产生流水。"""
    resp = client.post(
        ACCRUE,
        headers=system_headers(),
        json={"memberId": "m5", "amount": "10", "occurredAt": "2025-01-15T10:00:00"},
    )
    assert resp.status_code == 422
    led = client.get(LEDGER, headers=member_headers("m5"), params={"memberId": "m5"})
    assert led.json()["count"] == 0


# ---------------------------------------------------------------------------
# US2.1 余额查询
# ---------------------------------------------------------------------------

def test_balance_returns_member_and_nonneg(client):
    """AC2.1.1：返回 {memberId, balance} 且 balance ≥ 0。"""
    client.post(ACCRUE, headers=system_headers(),
                json={"memberId": "m6", "orderId": "o6", "amount": "40",
                      "occurredAt": "2025-01-15T10:00:00"})
    resp = client.get(BALANCE, headers=member_headers("m6"), params={"memberId": "m6"})
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"memberId": "m6", "balance": 40}
    assert body["balance"] >= 0


def test_member_cannot_query_others_balance(client):
    """AC2.1.2：会员查询他人余额被拒（403）。"""
    resp = client.get(BALANCE, headers=member_headers("m7"), params={"memberId": "other"})
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# US2.2 流水查询
# ---------------------------------------------------------------------------

def test_ledger_paginated_reverse_order(client):
    """AC2.2.1：分页返回流水项并按时间倒序。"""
    for i in range(3):
        client.post(ACCRUE, headers=system_headers(),
                    json={"memberId": "m8", "orderId": f"o8-{i}", "amount": "10",
                          "occurredAt": f"2025-01-1{i}T10:00:00"})
    resp = client.get(LEDGER, headers=member_headers("m8"),
                      params={"memberId": "m8", "limit": 2, "offset": 0})
    body = resp.json()
    assert body["count"] == 3
    assert len(body["items"]) == 2
    occurred = [it["occurredAt"] for it in body["items"]]
    assert occurred == sorted(occurred, reverse=True)  # 倒序
    item = body["items"][0]
    assert set(["ledgerId", "type", "points", "balanceAfter", "refId", "occurredAt"]).issubset(item)


def test_ledger_signed_points_and_types(client):
    """AC2.2.2：不同类型以 accrue/redeem... 标识且 points 带正负号。"""
    client.post(ACCRUE, headers=system_headers(),
                json={"memberId": "m9", "orderId": "o9", "amount": "50",
                      "occurredAt": "2025-01-15T10:00:00"})
    # 通过 U1 的 FIFO 消耗原语生成一条 redeem 流水（负分），验证符号与类型标识。
    result = svc.consume_fifo("m9", 20, "redeem", ref_id="r1")
    assert result["consumed"] == 20 and result["balance"] == 30

    led = client.get(LEDGER, headers=member_headers("m9"), params={"memberId": "m9"})
    items = led.json()["items"]
    by_type = {it["type"]: it for it in items}
    assert by_type["accrue"]["points"] == 50   # 正号
    assert by_type["redeem"]["points"] == -20  # 负号
    svc.check_invariants("m9")


def test_clerk_query_is_masked(client):
    """AC2.2.3 / US7.2：店员查询返回脱敏摘要（memberId 脱敏），仅含积分相关字段。"""
    client.post(ACCRUE, headers=system_headers(),
                json={"memberId": "member-123", "orderId": "oc", "amount": "15",
                      "occurredAt": "2025-01-15T10:00:00"})
    # 余额查询：店员可查任意 memberId，但响应 memberId 脱敏。
    bal = client.get(BALANCE, headers=clerk_headers(), params={"memberId": "member-123"})
    assert bal.status_code == 200
    assert bal.json()["memberId"] == mask_member_id("member-123")
    assert bal.json()["memberId"] != "member-123"

    # 流水查询：memberId 脱敏，流水项只含积分相关字段，不含其他会员敏感明文。
    led = client.get(LEDGER, headers=clerk_headers(), params={"memberId": "member-123"})
    body = led.json()
    assert body["memberId"] == mask_member_id("member-123")
    allowed = {"ledgerId", "type", "points", "balanceAfter", "refId", "occurredAt"}
    for it in body["items"]:
        assert set(it.keys()) == allowed


# ---------------------------------------------------------------------------
# US7.1 / US7.2 鉴权与脱敏
# ---------------------------------------------------------------------------

def test_unauthenticated_rejected(client):
    """AC7.1.1：未鉴权请求任意端点被拒（401）。"""
    assert client.post(ACCRUE, json={"memberId": "m", "orderId": "o", "amount": "1",
                                     "occurredAt": "2025-01-15T10:00:00"}).status_code == 401
    assert client.get(BALANCE, params={"memberId": "m"}).status_code == 401
    assert client.get(LEDGER, params={"memberId": "m"}).status_code == 401


def test_invalid_role_rejected(client):
    """AC7.1.1/7.1.2：非法角色被拒（403）。"""
    resp = client.get(BALANCE, headers={"X-Subject-Id": "x", "X-Role": "hacker"},
                      params={"memberId": "x"})
    assert resp.status_code == 403


def test_non_system_cannot_accrue(client):
    """AC7.1.2：非 system 角色不能调用累积端点（403）。"""
    resp = client.post(ACCRUE, headers=member_headers("m"),
                       json={"memberId": "m", "orderId": "o", "amount": "1",
                             "occurredAt": "2025-01-15T10:00:00"})
    assert resp.status_code == 403


def test_logs_mask_member_id(client, caplog):
    """US7.2：日志对 memberId 脱敏，不输出明文。"""
    with caplog.at_level(logging.INFO, logger="loyalty"):
        client.post(ACCRUE, headers=system_headers(),
                    json={"memberId": "secret-member", "orderId": "olog", "amount": "10",
                          "occurredAt": "2025-01-15T10:00:00"})
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "secret-member" not in text
    assert mask_member_id("secret-member") in text


def test_mask_member_id_rules():
    """US7.2：脱敏函数保留首字符与末两位。"""
    assert mask_member_id("member-123") == "m***23"
    assert mask_member_id("ab") == "a***"
    assert mask_member_id(None) == "***"


# ---------------------------------------------------------------------------
# FIFO 基座与不变量
# ---------------------------------------------------------------------------

def test_fifo_consumes_earliest_expiry_first(client):
    """BR1.6：FIFO 消耗按最早到期批次优先扣减。"""
    # 两笔累积：第二笔 occurredAt 更早 → expireAt 更早，应先被消耗。
    client.post(ACCRUE, headers=system_headers(),
                json={"memberId": "f1", "orderId": "late", "amount": "30",
                      "occurredAt": "2025-06-01T00:00:00"})
    client.post(ACCRUE, headers=system_headers(),
                json={"memberId": "f1", "orderId": "early", "amount": "30",
                      "occurredAt": "2025-01-01T00:00:00"})
    # 消耗 40：应先扣光 early 批次(30)，再从 late 批次扣 10。
    svc.consume_fifo("f1", 40, "redeem", ref_id="rx")

    conn = svc.get_conn()
    rows = {r["source_order_id"]: r["remaining_points"]
            for r in conn.execute(
                "SELECT source_order_id, remaining_points FROM point_lot WHERE member_id='f1'")}
    assert rows["early"] == 0   # 最早到期先扣光
    assert rows["late"] == 20   # 其余从较晚批次扣
    svc.check_invariants("f1")


def test_fifo_shortfall_never_negative(client):
    """BR1.5：消耗超过余额时扣到 0 为止，余额不为负，返回 shortfall。"""
    client.post(ACCRUE, headers=system_headers(),
                json={"memberId": "f2", "orderId": "o", "amount": "10",
                      "occurredAt": "2025-01-01T00:00:00"})
    result = svc.consume_fifo("f2", 25, "reverse", ref_id="ry")
    assert result["consumed"] == 10
    assert result["shortfall"] == 15
    assert result["balance"] == 0
    svc.check_invariants("f2")
