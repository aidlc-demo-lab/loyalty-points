> **摘要**：本文档为 Intent #1 会员积分系统首版的领域组件设计（2.6 Domain Design）。按"数据所有权 + 用例编排"把系统划分为 8 个组件：2 个数据组件（PointsAccount、PointsLedger）、4 个服务编排组件（AccrualService、RedemptionService、ReversalService、ExpiryService）、1 个配置组件（RateConfig）与 1 个横切组件（AccessControl）。核心是 PointsLedger 的"逐笔到期批次（PointLot）+ FIFO 消耗"模型，兑换/过期/退货回收统一复用它以保证"余额 = Σ 流水"且支持 12 个月按笔过期。每个实体只归属一个组件，依赖关系无环，数据库/券目录/鉴权/调度器均为外部依赖，不算组件。

# 组件目录（Components）— Intent #1 会员积分系统

## 1. 组件目录（事实来源）

```yaml
components:
  - name: PointsAccount
    summary: 积分账户与余额的所有者，维护"余额不为负"不变量。
    responsibilities:
      - 按 memberId 维护唯一积分账户与当前可用余额（FR1.1）
      - 首次累积时若账户不存在则自动建户（FR1.3）
      - 对外提供余额读取与余额增减（delta）原语，保证余额下界为 0（FR1.2、NFR4.3）
    depends_on: []
    entities:
      - name: Account
        identifier: memberId
        attributes: [memberId, balance, createdAt, updatedAt]
    external_dependencies:
      - SQLite（标准库 sqlite3，单文件持久化）

  - name: PointsLedger
    summary: 积分流水与逐笔到期批次的所有者，是账务一致性与 FIFO 的核心。
    responsibilities:
      - 逐笔记录所有积分变动流水（accrue/redeem/expire/reverse），每条含带符号 points 与 balanceAfter（FR3.2、NFR4.2）
      - 为每笔累积建立独立到期批次 PointLot（记 expireAt、剩余量），支撑 12 个月按笔过期（FR2.4、FR5.1）
      - 提供"FIFO 消耗 N 积分"原语：按最早到期批次优先扣减剩余量，供兑换/过期/退货回收统一调用（FR4.4、FR5.3、FR6）
      - 提供按 memberId 的流水分页查询（倒序，FR3.2、FR3.3）
    depends_on: []
    entities:
      - name: LedgerEntry
        identifier: ledgerId
        attributes: [ledgerId, memberId, type, points, balanceAfter, refId, occurredAt, createdAt]
      - name: PointLot
        identifier: lotId
        attributes: [lotId, memberId, sourceOrderId, sourceLedgerId, originalPoints, remainingPoints, earnedAt, expireAt, status]
    external_dependencies:
      - SQLite（标准库 sqlite3）

  - name: AccrualService
    summary: 消费累积用例编排：幂等、算分、建户、写流水与批次。
    responsibilities:
      - 接收上游消费事件 {memberId, orderId, amount, occurredAt}，校验入参（FR2.1、AC1.1.5）
      - 以 orderId 为幂等键去重，重复推送返回首次结果（FR2.3、AC1.1.3、Q8=A）
      - 读取当前倍率（默认 1.0）按 floor(amount×rate) 算分（FR2.2），委托 PointsAccount 增额、PointsLedger 写 accrue 流水并建到期批次（FR2.4/2.5）
      - 保存"订单→累积结果"记录，供退货回收按 orderId 关联原累积（FR6.1）
    depends_on: [PointsAccount, PointsLedger, RateConfig]
    entities:
      - name: OrderAccrual
        identifier: orderId
        attributes: [orderId, memberId, amount, rateApplied, pointsEarned, ledgerId, occurredAt]
    external_dependencies:
      - 上游调用方（POS / 线上商城，消费事件来源，Q7=A）

  - name: RedemptionService
    summary: 积分兑换优惠券用例编排：校验余额、FIFO 扣分、生成兑换记录。
    responsibilities:
      - 接收 {memberId, couponId}（及可选 requestId），按券目录提供的所需积分数校验可用余额（FR4.1/4.2）
      - 余额充足时委托 PointsLedger 按 FIFO 扣减、PointsAccount 减额，写 redeem 流水并生成兑换记录（FR4.3）
      - 以 requestId 为幂等键（缺省按 (memberId,couponId) 短窗去重），防重复扣分（FR4.5、Q12 推荐 A）
    depends_on: [PointsAccount, PointsLedger]
    entities:
      - name: Redemption
        identifier: redemptionId
        attributes: [redemptionId, memberId, couponId, pointsSpent, requestId, status, createdAt]
    external_dependencies:
      - 优惠券目录系统（提供 couponId→所需积分，券发放/核销不在本系统，Q4=A）

  - name: ReversalService
    summary: 退货按比例回收积分用例编排：关联原累积、按比例扣回、记录差额。
    responsibilities:
      - 接收 {memberId, orderId, refundAmount}，按 orderId 关联 AccrualService 的原累积记录（FR6.1）
      - 按 floor(原积分 × refundAmount/原金额) 计算应回收积分（FR6.2、Q13 推荐 A）
      - 委托 PointsLedger 按 FIFO 扣回、余额不为负；不足则扣到 0，差额记入 shortfall 仅记录不追讨（FR6.3、Q11 推荐 A）
      - 写 reverse 流水并生成回收记录，以 orderId 幂等（FR6.4、AC5.1.4）
    depends_on: [PointsAccount, PointsLedger, AccrualService]
    entities:
      - name: Reversal
        identifier: reversalId
        attributes: [reversalId, orderId, memberId, refundAmount, pointsReversed, shortfall, createdAt]
    external_dependencies:
      - 上游调用方（退货/撤销事件来源）

  - name: ExpiryService
    summary: 积分过期清算（内部定时任务，非对外 API），按 FIFO 使到期批次过期。
    responsibilities:
      - 扫描 expireAt 已过且 remainingPoints>0 的批次，按 FIFO 使其过期（FR5.2/5.3、Q10 推荐 A）
      - 委托 PointsAccount 减额、PointsLedger 写 expire 流水，余额不为负（FR5.4、AC4.1.4）
      - 任务可重复运行且幂等：同一批次不重复过期（FR5.4、AC4.1.3、NFR4.4）
    depends_on: [PointsAccount, PointsLedger]
    entities: []
    external_dependencies:
      - 定时调度器（cron / 外部触发；首版可由内部触发端点或定时函数驱动）

  - name: RateConfig
    summary: 全局积分倍率配置与变更审计的所有者。
    responsibilities:
      - 维护全局单一倍率 rate（默认 1.0，未配置即默认），供 AccrualService 读取（FR7.1、Q5=A）
      - 提供运营配置倍率的写入；变更仅对之后消费生效、不回溯（FR7.2、Q14 推荐 A）
      - 记录倍率变更历史（值/时间/操作者）供审计（FR7.3）
    depends_on: []
    entities:
      - name: RateConfig
        identifier: configKey
        attributes: [configKey, rate, updatedAt, updatedBy]
      - name: RateChange
        identifier: changeId
        attributes: [changeId, oldRate, newRate, changedAt, changedBy]
    external_dependencies:
      - SQLite（标准库 sqlite3）

  - name: AccessControl
    summary: 横切的鉴权与角色可见性，在 API 层对所有请求生效（无业务实体）。
    responsibilities:
      - 对所有对外 API 强制鉴权，未授权拒绝（FR8.1、AC7.1.1）
      - 解析调用主体与角色（会员/店员/运营），限定数据可见范围：会员仅本人、店员可按 memberId 查且脱敏、运营可配置（FR8.2、AC2.1.2/2.2.3/7.1.2）
      - 保障日志/响应不输出敏感明文、memberId 脱敏（FR8.3、NFR2.2、US7.2）
    depends_on: []
    entities: []
    external_dependencies:
      - 鉴权来源（首版以轻量 token/角色头模拟，不接真实 IdP，见 Q20）
```

## 2. 组件关系图

```mermaid
graph TD
    subgraph API 层
        AC[AccessControl 横切鉴权]
    end
    ACC[AccrualService 累积]
    RED[RedemptionService 兑换]
    REV[ReversalService 退货回收]
    EXP[ExpiryService 过期清算]
    RC[RateConfig 倍率配置]
    ACCT[PointsAccount 账户/余额]
    LED[PointsLedger 流水/批次 FIFO]

    AC -.网关式保护所有端点.-> ACC
    AC -.-> RED
    AC -.-> REV
    AC -.-> RC

    ACC --> ACCT
    ACC --> LED
    ACC --> RC
    RED --> ACCT
    RED --> LED
    REV --> ACCT
    REV --> LED
    REV --> ACC
    EXP --> ACCT
    EXP --> LED

    ACCT -. 持久化 .-> DB[(SQLite 外部依赖)]
    LED -. 持久化 .-> DB
    RC -. 持久化 .-> DB
    RED -. couponId→所需积分 .-> COUP[优惠券目录 外部依赖]
    EXP -. 触发 .-> SCH[定时调度器 外部依赖]
```

> AccessControl 为横切组件，在 API 层对各服务组件的端点统一加鉴权与可见性守卫（图中虚线），不参与业务数据依赖，因此不构成环。

## 3. 组件汇总表

| 组件 | 职责 | 依赖 | 拥有的实体 |
|---|---|---|---|
| PointsAccount | 账户与余额，余额不为负不变量 | （仅外部 SQLite） | Account |
| PointsLedger | 逐笔流水 + 到期批次 + FIFO 消耗原语 + 流水查询 | （仅外部 SQLite） | LedgerEntry、PointLot |
| AccrualService | 累积编排：幂等、算分、建户、写流水/批次、存订单累积 | PointsAccount、PointsLedger、RateConfig | OrderAccrual |
| RedemptionService | 兑换编排：校验余额、FIFO 扣分、生成兑换记录、幂等 | PointsAccount、PointsLedger | Redemption |
| ReversalService | 退货回收编排：关联原累积、按比例 FIFO 扣回、shortfall、幂等 | PointsAccount、PointsLedger、AccrualService | Reversal |
| ExpiryService | 过期清算任务：FIFO 过期、写流水、可重跑幂等 | PointsAccount、PointsLedger | （无） |
| RateConfig | 全局倍率配置（默认 1.0）+ 变更历史审计 | （仅外部 SQLite） | RateConfig、RateChange |
| AccessControl | 横切鉴权与角色可见性、脱敏 | （仅外部鉴权来源） | （无） |

## 4. 实体归属表（每个实体只归属一个组件）

| 实体 | 归属组件 | 标识 | 关键属性 | 支撑需求 |
|---|---|---|---|---|
| Account | PointsAccount | memberId | balance、createdAt | FR1 |
| LedgerEntry | PointsLedger | ledgerId | type、points(带符号)、balanceAfter、refId、occurredAt | FR3.2、NFR4.2 |
| PointLot | PointsLedger | lotId | expireAt、originalPoints、remainingPoints、status | FR2.4、FR5.1 |
| OrderAccrual | AccrualService | orderId | pointsEarned、amount、rateApplied、ledgerId | FR2.3、FR6.1 |
| Redemption | RedemptionService | redemptionId | couponId、pointsSpent、requestId、status | FR4 |
| Reversal | ReversalService | reversalId | orderId、refundAmount、pointsReversed、shortfall | FR6 |
| RateConfig | RateConfig | configKey | rate、updatedAt、updatedBy | FR7.1/7.2 |
| RateChange | RateConfig | changeId | oldRate、newRate、changedAt、changedBy | FR7.3 |

> 注：PointLot 与 OrderAccrual 都与"一笔累积"相关，但归属不同组件——PointLot 是**余额口径**的到期批次（供 FIFO 扣减/过期），由流水组件拥有；OrderAccrual 是**订单维度**的幂等与退货关联记录，由累积编排组件拥有。二者一对一但职责不同，不重复承载同一不变量。

## 5. 拆分理由表

| 决策 | 为什么这样分 | 若不这样分的代价 |
|---|---|---|
| 账户（PointsAccount）与流水/批次（PointsLedger）分开 | 账户只守"当前余额、不为负"一个不变量，职责单一；流水/批次承载"逐笔可追溯 + 到期 + FIFO"复杂逻辑 | 合并会让一个组件同时负责简单余额与复杂批次，难以独立测试与演进 |
| FIFO 消耗原语集中在 PointsLedger | 兑换、过期、退货回收三处都要"按最早到期批次扣减"，集中一处避免三份实现不一致 | 分散实现会导致 FIFO 口径漂移，破坏"余额 = Σ 流水"一致性 |
| 累积/兑换/回收/过期各自为独立服务组件 | 每个是独立用例、独立幂等键与接口，便于按 Unit 分 PR 增量交付 | 合并成一个"积分服务"会形成大聚合，PR 粒度过大、并行度低 |
| OrderAccrual 由 AccrualService 拥有 | 幂等（orderId）与退货关联是累积用例的职责，放编排组件最内聚 | 放到流水组件会让流水组件承担订单语义，越界 |
| RateConfig 独立成组件 | 倍率是配置而非账务，变更有自己的审计历史与生效语义 | 混入累积服务会让配置变更与账务逻辑耦合 |
| AccessControl 作为横切组件、无实体 | 鉴权/可见性是 API 层统一关注点，作用于所有端点 | 把鉴权散入各业务组件会重复实现、易漏 |

## 6. 假设与待确认事项

- [假设] 首版以**单体单服务**部署（一个 FastAPI 服务 + SQLite 单文件），上述组件为同进程内的模块边界，不做物理拆分（见 Q18，推荐选项 A）。
- [假设] **PointLot 逐笔到期 + FIFO 消耗**作为兑换/过期/回收的统一扣减基础，是本设计的核心数据模型选择（见 Q19，推荐选项 A；源自 Q10=推荐 A）。
- [假设] AccessControl 首版以**轻量 token/角色头模拟**身份与角色，不接入真实 IdP（见 Q20，推荐选项 A）。
- [假设] AccrualService 从一开始即通过 RateConfig 读取倍率（未配置默认 1.0）；倍率写入端点在后续 Unit（U5）补齐，不影响累积先行（见 Q19）。
