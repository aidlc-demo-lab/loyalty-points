"""U2 积分兑换优惠券 —— 验收测试。

覆盖 US3.1 / AC3.1.1–AC3.1.5 及 US7.1（鉴权）。
使用 fastapi.testclient.TestClient，内存 SQLite 每个用例重置（见 conftest.py）。
扣分统一走 U1 的 FIFO 原语（consume_fifo），本测试校验其效果而非重复实现。
"""
from app.coupon_catalog import get_required_points
from app.services import points as svc

import pytest

ACCRUE = "/points/accrue"
BALANCE = "/points/balance"
LEDGER = "/points/ledger"
REDEEM = "/points/redeem"

COUPON = "COUPON-20"          # 券目录中所需 200 分
COUPON_REQUIRED = 200


def system_headers(subject="order-sys"):
    """上游系统角色（可调用累积端点）。"""
    return {"X-Subject-Id": subject, "X-Role": "system"}


def member_headers(member_id):
    """会员角色（仅能为本人兑换/查询）。"""
    return {"X-Subject-Id": member_id, "X-Role": "member"}


def clerk_headers(subject="clerk-1"):
    return {"X-Subject-Id": subject, "X-Role": "clerk"}


def _seed_points(client, member_id, order_id, amount, occurred_at="2025-01-15T10:00:00"):
    """通过 U1 累积端点为会员铺底积分。"""
    resp = client.post(
        ACCRUE,
        headers=system_headers(),
        json={"memberId": member_id, "orderId": order_id, "amount": str(amount),
              "occurredAt": occurred_at},
    )
    assert resp.status_code == 201
    return resp.json()


# ---------------------------------------------------------------------------
# AC3.1.1 / AC3.1.3 余额充足：扣分、生成 redemptionId 与 redeem 流水、余额减少
# ---------------------------------------------------------------------------

def test_redeem_success_deducts_and_creates_record(client):
    """AC3.1.1：余额充足时兑换成功，返回 {redemptionId, pointsSpent, balance}、扣减积分。"""
    _seed_points(client, "r1", "o-r1", 300)  # 余额 300
    resp = client.post(REDEEM, headers=member_headers("r1"),
                       json={"memberId": "r1", "couponId": COUPON})
    assert resp.status_code == 201
    body = resp.json()
    assert body["pointsSpent"] == COUPON_REQUIRED      # 照券目录值扣分
    assert body["balance"] == 300 - COUPON_REQUIRED    # 余额正确减少
    assert isinstance(body["redemptionId"], int)

    # 余额查询一致。
    bal = client.get(BALANCE, headers=member_headers("r1"), params={"memberId": "r1"})
    assert bal.json()["balance"] == 100
    svc.check_invariants("r1")


def test_redeem_writes_negative_redeem_ledger_via_fifo(client):
    """AC3.1.3：兑换按 FIFO 扣分并生成一条 redeem 流水（points 为负、带 balanceAfter）。"""
    # 两笔累积：late 到期更晚、early 到期更早，FIFO 应先消耗 early。
    _seed_points(client, "r2", "late", 150, "2025-06-01T00:00:00")
    _seed_points(client, "r2", "early", 150, "2025-01-01T00:00:00")

    resp = client.post(REDEEM, headers=member_headers("r2"),
                       json={"memberId": "r2", "couponId": COUPON})
    assert resp.status_code == 201
    redemption_id = resp.json()["redemptionId"]

    # 流水中应出现一条 redeem、points=-200、balanceAfter=100，refId 关联兑换记录。
    led = client.get(LEDGER, headers=member_headers("r2"), params={"memberId": "r2"})
    redeem_items = [it for it in led.json()["items"] if it["type"] == "redeem"]
    assert len(redeem_items) == 1
    assert redeem_items[0]["points"] == -COUPON_REQUIRED
    assert redeem_items[0]["balanceAfter"] == 100
    assert redeem_items[0]["refId"] == str(redemption_id)

    # FIFO：先扣光 early(150)，再从 late 扣 50。
    conn = svc.get_conn()
    rows = {r["source_order_id"]: r["remaining_points"]
            for r in conn.execute(
                "SELECT source_order_id, remaining_points FROM point_lot WHERE member_id='r2'")}
    assert rows["early"] == 0
    assert rows["late"] == 100
    svc.check_invariants("r2")


# ---------------------------------------------------------------------------
# AC3.1.2 余额不足：拒绝、不扣减、不生成记录
# ---------------------------------------------------------------------------

def test_redeem_insufficient_balance_rejected(client):
    """AC3.1.2：余额 < 所需积分时返回『积分不足』，不扣减、不生成记录。"""
    _seed_points(client, "r3", "o-r3", 50)  # 余额 50 < 200
    resp = client.post(REDEEM, headers=member_headers("r3"),
                       json={"memberId": "r3", "couponId": COUPON})
    assert resp.status_code == 400
    assert resp.json()["detail"] == "积分不足"

    # 余额未变、无兑换记录、无 redeem 流水。
    bal = client.get(BALANCE, headers=member_headers("r3"), params={"memberId": "r3"})
    assert bal.json()["balance"] == 50
    conn = svc.get_conn()
    assert conn.execute(
        "SELECT COUNT(*) c FROM redemption WHERE member_id='r3'").fetchone()["c"] == 0
    led = client.get(LEDGER, headers=member_headers("r3"), params={"memberId": "r3"})
    assert [it for it in led.json()["items"] if it["type"] == "redeem"] == []
    svc.check_invariants("r3")


# ---------------------------------------------------------------------------
# AC3.1.4 幂等：重复提交不重复扣分
# ---------------------------------------------------------------------------

def test_redeem_idempotent_by_request_id(client):
    """AC3.1.4：同一 requestId 重复提交不重复扣分，返回首次结果。"""
    _seed_points(client, "r4", "o-r4", 300)
    payload = {"memberId": "r4", "couponId": COUPON, "requestId": "req-1"}
    first = client.post(REDEEM, headers=member_headers("r4"), json=payload)
    assert first.status_code == 201
    first_body = first.json()

    second = client.post(REDEEM, headers=member_headers("r4"), json=payload)
    assert second.status_code == 200  # 幂等命中
    assert second.json()["redemptionId"] == first_body["redemptionId"]
    assert second.json()["pointsSpent"] == COUPON_REQUIRED

    # 仅扣一次：余额仍为 100，兑换记录仅一条。
    bal = client.get(BALANCE, headers=member_headers("r4"), params={"memberId": "r4"})
    assert bal.json()["balance"] == 100
    conn = svc.get_conn()
    assert conn.execute(
        "SELECT COUNT(*) c FROM redemption WHERE member_id='r4'").fetchone()["c"] == 1
    svc.check_invariants("r4")


def test_redeem_idempotent_default_window_same_member_coupon(client):
    """AC3.1.4：缺省 requestId 时，短窗内同 (memberId, couponId) 重复提交不重复扣分。"""
    _seed_points(client, "r5", "o-r5", 300)
    body = {"memberId": "r5", "couponId": COUPON}
    first = client.post(REDEEM, headers=member_headers("r5"), json=body)
    assert first.status_code == 201
    second = client.post(REDEEM, headers=member_headers("r5"), json=body)
    assert second.status_code == 200
    assert second.json()["redemptionId"] == first.json()["redemptionId"]

    bal = client.get(BALANCE, headers=member_headers("r5"), params={"memberId": "r5"})
    assert bal.json()["balance"] == 100  # 只扣一次
    svc.check_invariants("r5")


def test_redeem_different_coupon_not_deduped(client):
    """AC3.1.4 边界：不同 couponId 不应被误判为重复，各自独立扣分。"""
    _seed_points(client, "r6", "o-r6", 500)
    r1 = client.post(REDEEM, headers=member_headers("r6"),
                     json={"memberId": "r6", "couponId": "COUPON-10"})   # 100
    r2 = client.post(REDEEM, headers=member_headers("r6"),
                     json={"memberId": "r6", "couponId": "COUPON-20"})   # 200
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.json()["redemptionId"] != r2.json()["redemptionId"]
    bal = client.get(BALANCE, headers=member_headers("r6"), params={"memberId": "r6"})
    assert bal.json()["balance"] == 500 - 100 - 200  # 两次都扣
    svc.check_invariants("r6")


# ---------------------------------------------------------------------------
# AC3.1.5 仅生成兑换记录/券标识，不做券发放核销
# ---------------------------------------------------------------------------

def test_redeem_only_creates_record_no_issuance(client):
    """AC3.1.5：兑换仅生成兑换记录/券标识（couponId），不涉及券发放与核销。"""
    _seed_points(client, "r7", "o-r7", 300)
    resp = client.post(REDEEM, headers=member_headers("r7"),
                       json={"memberId": "r7", "couponId": COUPON})
    assert resp.status_code == 201
    rec = svc.get_redemption(resp.json()["redemptionId"])
    # 记录含券标识 couponId 与兑换状态；系统侧只有这条记录，无发放/核销字段或动作。
    assert rec["couponId"] == COUPON
    assert rec["memberId"] == "r7"
    assert rec["pointsSpent"] == COUPON_REQUIRED
    assert rec["status"] == "confirmed"


def test_redeem_unknown_coupon_rejected(client):
    """边界：券目录中不存在的 couponId 被拒（404），不扣减。"""
    _seed_points(client, "r8", "o-r8", 300)
    resp = client.post(REDEEM, headers=member_headers("r8"),
                       json={"memberId": "r8", "couponId": "NOPE"})
    assert resp.status_code == 404
    bal = client.get(BALANCE, headers=member_headers("r8"), params={"memberId": "r8"})
    assert bal.json()["balance"] == 300
    assert get_required_points("NOPE") is None


# ---------------------------------------------------------------------------
# US7.1 鉴权
# ---------------------------------------------------------------------------

def test_redeem_requires_auth(client):
    """AC7.1.1：未鉴权的兑换请求被拒（401）。"""
    resp = client.post(REDEEM, json={"memberId": "r9", "couponId": COUPON})
    assert resp.status_code == 401


def test_redeem_member_cannot_redeem_for_others(client):
    """AC7.1.2：会员不能为他人兑换（403）。"""
    _seed_points(client, "r10", "o-r10", 300)
    resp = client.post(REDEEM, headers=member_headers("attacker"),
                       json={"memberId": "r10", "couponId": COUPON})
    assert resp.status_code == 403


def test_redeem_non_member_role_rejected(client):
    """AC7.1.2：非会员角色（如店员）不能发起兑换（403）。"""
    _seed_points(client, "r11", "o-r11", 300)
    resp = client.post(REDEEM, headers=clerk_headers(),
                       json={"memberId": "r11", "couponId": COUPON})
    assert resp.status_code == 403


def test_redeem_missing_field_rejected(client):
    """入参校验：缺少 couponId 返回 422。"""
    resp = client.post(REDEEM, headers=member_headers("r12"),
                       json={"memberId": "r12"})
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# AC3.1.4 / Review#1 幂等键按会员隔离：不同会员用相同 requestId 互不影响
# ---------------------------------------------------------------------------

def test_redeem_same_request_id_different_members_isolated(client):
    """Review#1：不同会员使用相同 requestId 时互不影响，各自独立扣分。

    修复前 requestId 全局唯一，会员 B 用会员 A 的 requestId 会命中 A 的兑换结果且 B 不被扣分；
    修复后幂等键为 (memberId, requestId)，A、B 各自独立成单。
    """
    _seed_points(client, "A", "o-A", 300)
    _seed_points(client, "B", "o-B", 300)
    shared = "shared-req"

    ra = client.post(REDEEM, headers=member_headers("A"),
                     json={"memberId": "A", "couponId": COUPON, "requestId": shared})
    rb = client.post(REDEEM, headers=member_headers("B"),
                     json={"memberId": "B", "couponId": COUPON, "requestId": shared})

    # 两会员都兑换成功、各扣各的分、兑换记录相互独立。
    assert ra.status_code == 201 and rb.status_code == 201
    assert ra.json()["redemptionId"] != rb.json()["redemptionId"]

    bal_a = client.get(BALANCE, headers=member_headers("A"), params={"memberId": "A"})
    bal_b = client.get(BALANCE, headers=member_headers("B"), params={"memberId": "B"})
    assert bal_a.json()["balance"] == 100   # B 使用相同 requestId 不影响 A
    assert bal_b.json()["balance"] == 100   # B 确实被扣分，而非命中 A 的结果

    # 各自的 requestId 仍对本会员幂等：A 重放只返回首次结果、不再扣分。
    ra2 = client.post(REDEEM, headers=member_headers("A"),
                      json={"memberId": "A", "couponId": COUPON, "requestId": shared})
    assert ra2.status_code == 200
    assert ra2.json()["redemptionId"] == ra.json()["redemptionId"]
    assert client.get(BALANCE, headers=member_headers("A"),
                      params={"memberId": "A"}).json()["balance"] == 100

    svc.check_invariants("A")
    svc.check_invariants("B")


# ---------------------------------------------------------------------------
# Review#2 原子性：确认步骤失败时整笔回滚，积分不被扣减、不留记录
# ---------------------------------------------------------------------------

def test_redeem_confirm_failure_rolls_back_no_deduction(client, monkeypatch):
    """Review#2：扣分后确认步骤失败时，兑换事务整体回滚——积分不被扣减、无兑换记录、无 redeem 流水。

    通过注入 _confirm_redemption 抛错模拟确认失败；由于扣分走 consume_fifo(commit=False)
    与建记录、确认同属一个事务，失败时 rollback 能撤销扣分。
    """
    _seed_points(client, "fail1", "o-fail1", 300)

    def _boom(conn, redemption_id, ledger_id):
        raise RuntimeError("模拟确认步骤失败")

    monkeypatch.setattr(svc, "_confirm_redemption", _boom)

    with pytest.raises(RuntimeError):
        svc.redeem("fail1", COUPON)

    # 余额未变、无兑换记录、无 redeem 流水、批次剩余量未被扣减。
    assert svc.get_balance("fail1") == 300
    conn = svc.get_conn()
    assert conn.execute(
        "SELECT COUNT(*) c FROM redemption WHERE member_id='fail1'").fetchone()["c"] == 0
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE member_id='fail1' AND type='redeem'"
    ).fetchone()["c"] == 0
    svc.check_invariants("fail1")

    # 回滚后系统仍可正常兑换（移除故障注入）。
    monkeypatch.undo()
    ok = client.post(REDEEM, headers=member_headers("fail1"),
                     json={"memberId": "fail1", "couponId": COUPON})
    assert ok.status_code == 201
    assert ok.json()["balance"] == 100
    svc.check_invariants("fail1")
