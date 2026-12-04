> **摘要**：本文档把会员积分系统首版拆为 5 个 Unit（2.7 Units Generation）。U1 为 walking skeleton（账户+累积+余额/流水查询+基础鉴权），是最小可运行端到端切片，也是其余 Unit 共用的数据模型与 FIFO 基座；U2 兑换、U3 过期清算、U4 退货回收、U5 倍率配置均只依赖 U1，互不依赖、可并行。依赖 DAG 无环。9 个 Must/Should 故事全部分配到 Unit，每个 Unit 可在一次代码生成（一个 PR 含测试）内完成。

# 工作单元（Units of Work）— Intent #1 会员积分系统

## 1. Unit 定义表

| Unit ID | 名称 | 职责 | 类型 kind | 复杂度 | 覆盖的故事 |
|---|---|---|---|---|---|
| U1 | 积分账户、累积与查询（walking skeleton） | 建立 Account/LedgerEntry/PointLot 数据模型与 FIFO 消耗原语；实现累积、余额查询、流水分页查询；内建鉴权与角色可见性/脱敏 | service | L | US1.1、US2.1、US2.2、US7.1、US7.2 |
| U2 | 积分兑换优惠券 | 校验余额、按 FIFO 扣分、生成兑换记录、requestId 幂等 | service | M | US3.1 |
| U3 | 积分过期清算 | 内部任务按 FIFO 使到期批次过期、写 expire 流水、可重跑幂等 | service | M | US4.1 |
| U4 | 退货按比例回收积分 | 按 orderId 关联原累积、按比例 FIFO 扣回、shortfall、orderId 幂等 | service | M | US5.1 |
| U5 | 运营倍率配置 | 配置全局倍率、变更仅对后续生效、记录变更历史供审计 | service | S | US6.1 |

## 2. 各 Unit 的边界、实现说明与约束

### U1 积分账户、累积与查询（walking skeleton）
- **做什么**：
  - 数据模型：`Account(memberId, balance)`、`LedgerEntry(ledgerId, memberId, type, points, balanceAfter, refId, occurredAt)`、`PointLot(lotId, memberId, sourceOrderId, originalPoints, remainingPoints, earnedAt, expireAt, status)`；SQLite 建表（测试用内存库）。
  - `POST /points/accrue`：入参 `{memberId, orderId, amount, occurredAt}`；以 orderId 幂等（AC1.1.3）；账户不存在自动建户（AC1.1.2）；按 `floor(amount×rate)`（rate 默认 1.0，读取 RateConfig 默认值）算分（AC1.1.1）；写 `accrue` 流水并建批次 `expireAt=occurredAt+12 个月`（AC1.1.4）；入参非法拒绝（AC1.1.5）；返回 `{pointsEarned, balance, ledgerId, expireAt}`。
  - `GET /points/balance?memberId=`：返回 `{memberId, balance}`，`balance≥0`（AC2.1.1）。
  - `GET /points/ledger?memberId=`：分页倒序返回流水项（AC2.2.1/2.2.2），默认单页 ≤50（NFR1.2）。
  - 鉴权横切：所有端点强制鉴权（AC7.1.1）；会员仅本人（AC2.1.2）；店员可按 memberId 查且返回脱敏摘要（AC2.2.3、Q15=A）；日志 memberId 脱敏（US7.2）。
  - FIFO 消耗原语：实现"按最早到期批次扣减 N 积分"的内部函数（本 Unit 仅累积用到增量，但原语在此定义，供 U2/U3/U4 复用）。
- **边界**：不含兑换/过期/回收/倍率写入端点；倍率只读默认值 1.0。
- **约束**：余额 = Σ 流水 points = Σ 批次 remainingPoints（NFR4.2）；余额不为负（FR1.2）；保留既有 `/health` 接口与测试。

### U2 积分兑换优惠券
- **做什么**：`POST /points/redeem`，入参 `{memberId, couponId, requestId?}`；所需积分来自券目录（首版以桩/映射提供，Q12 推荐 A）；校验余额不足则拒绝不扣减（AC3.1.2）；充足则调用 U1 的 FIFO 原语扣分、写 `redeem` 流水、生成 `Redemption{redemptionId, pointsSpent}`（AC3.1.1/3.1.3）；requestId 幂等（AC3.1.4）；券发放核销不在本系统（AC3.1.5、Q4=A）。
- **边界**：不生成/核销优惠券；不定价（照券目录值扣分）。
- **约束**：扣分走 U1 的统一 FIFO 原语，禁止自行实现扣减；余额不为负。

### U3 积分过期清算
- **做什么**：内部过期任务（可由内部触发端点或定时函数驱动，非对外业务 API）；扫描 `expireAt<now 且 remainingPoints>0` 的批次，按 FIFO 过期（AC4.1.2）；减余额、写 `expire` 流水（AC4.1.1）；同一批次不重复过期、任务可重跑（AC4.1.3）；过期后余额不为负（AC4.1.4）。
- **边界**：不处理退货差额（那是 U4）；不改变未到期批次。
- **约束**：幂等以批次 status/remaining 为准；复用 U1 的批次与流水模型。

### U4 退货按比例回收积分
- **做什么**：`POST /points/reverse`，入参 `{memberId, orderId, refundAmount}`；按 orderId 关联 U1 累积的 `OrderAccrual` 原记录；按 `floor(原积分×refundAmount/原金额)` 计算应回收（AC5.1.1、Q13 推荐 A）；余额足额则全额扣回（AC5.1.2），不足则扣到 0、差额记 `shortfall` 仅记录（AC5.1.3、Q11 推荐 A）；写 `reverse` 流水，返回 `{pointsReversed, balance, shortfall}`；orderId 幂等（AC5.1.4）。
- **边界**：不追讨 shortfall；不允许负余额。
- **约束**：扣回走 U1 的 FIFO 原语；依赖 U1 的 OrderAccrual 记录存在。

### U5 运营倍率配置
- **做什么**：`PUT /config/accrual-rate`，入参 `{rate}`；保存全局倍率、返回 `{rate, updatedAt}`，未配置默认 1.0（AC6.1.1）；变更仅对之后累积生效、不回溯（AC6.1.2、Q14 推荐 A）；记录 `RateChange{oldRate,newRate,changedAt,changedBy}`（AC6.1.3）；仅运营角色可调用（FR8.2）。
- **边界**：不区分渠道/品类（Q5=A）；不回溯重算历史流水。
- **约束**：U1 的累积已读取 RateConfig 默认值，本 Unit 把"默认值"升级为"可配置值"，不改累积端点契约。

## 3. 依赖 DAG

```mermaid
graph TD
    U1[U1 账户/累积/查询 walking skeleton] --> U2[U2 兑换]
    U1 --> U3[U3 过期清算]
    U1 --> U4[U4 退货回收]
    U1 --> U5[U5 倍率配置]
```

```yaml
units:
  - name: U1
    depends_on: []
  - name: U2
    depends_on: [U1]
  - name: U3
    depends_on: [U1]
  - name: U4
    depends_on: [U1]
  - name: U5
    depends_on: [U1]
```

> U2–U5 仅依赖 U1，彼此无依赖，可并行开发。U4 在功能上会与 U3（过期）联测 shortfall 场景，但不构成代码依赖（FIFO 原语在 U1），故 DAG 不设 U4→U3 边；排期上将二者放同一 Bolt 便于联测（见 bolt-plan.md）。

## 4. 故事 → Unit 映射表

| 故事 | 优先级 | Unit |
|---|---|---|
| US1.1 推送消费事件累积积分 | Must | U1 |
| US2.1 会员查询积分余额 | Must | U1 |
| US2.2 查询积分流水明细 | Must | U1 |
| US3.1 会员用积分兑换优惠券 | Must | U2 |
| US4.1 到期积分自动过期 | Must | U3 |
| US5.1 退货按比例回收积分 | Must | U4 |
| US6.1 运营配置全局积分倍率 | Should | U5 |
| US7.1 接口鉴权与最小权限 | Must | U1 |
| US7.2 敏感信息最小化与脱敏 | Should | U1 |

> 全部 Must/Should 故事均已分配。US7.1/US7.2（鉴权与脱敏）随第一批端点在 U1 落地——这些端点本身必须受鉴权保护（AC2.1.2、AC2.2.3），后续 Unit 复用同一鉴权机制。

## 5. 假设与待确认事项

- [假设] U1 以较大粒度合并"账户+累积+查询+鉴权"作为 walking skeleton，而非进一步细拆，因这些共用同一数据模型且鉴权是端点前提（见 Q22，推荐选项 A）。
- [假设] 各 Unit 为同一单体服务内的模块，不独立部署（见 Q18，推荐选项 A）。
- [假设] FIFO 消耗原语在 U1 统一实现、U2/U3/U4 复用（见 Q19，推荐选项 A）。
