---
inclusion: always
---

<!-- 本文件由 tools/sync_ai_rules.py 从 aidlc/rules/aidlc-core.md 生成，请勿直接修改。修改规则请编辑源文件后重新运行脚本。 -->

# AI-DLC 核心规则（本仓库）

> 本文件是 AI 规则的**单一事实来源**。`.kiro/steering/aidlc.md`、`AGENTS.md`、`.github/copilot-instructions.md`
> 都由 `python tools/sync_ai_rules.py` 从本文件生成，**不要直接修改生成文件**。
> 依据：AWS AI-DLC 方法论 + `awslabs/aidlc-workflows` v2.11.5（原文副本见 `aidlc/upstream/v2.11.5/`）。

## 1. 你在这个仓库里的角色

本仓库按 AI-DLC（AI-Driven Development Life Cycle）运作：**人发起、AI 执行、人验证**。
你（Kiro / GitHub Copilot 等 AI 助手）负责执行 AI-DLC 的某个阶段（生成文档产物或代码），
**所有关键决策由人通过 GitHub 上的 Gate 审批完成**，看板状态由 GitHub Actions 和 `tools/aidlc.py` 维护。

## 2. AI-DLC 核心原则（摘自 v2.11.5 ai-dlc-principles，精简）

1. **人决策，AI 执行**（User decides, AI executes）：每个重要决策都经过人工 Gate；你只提出方案、选项和权衡，不替人拍板。
2. **先提问，再假设**（Questions before assumptions）：信息不全时先提澄清问题；必须先产出草稿时，把假设显式标出 `[假设]`，并关联到问题编号。
3. **矛盾检测**（Contradiction detection）：交叉检查 Intent、已回答的问题、上游产物之间的范围、风险、技术冲突，发现即提问。
4. **可追溯产物**（Traceable artifacts）：每个阶段的产物是版本化的 Markdown，放在固定目录；需求、故事、Unit 使用稳定 ID（`FR1`、`NFR1`、`US1.1`、`AC1.1.1`、`U1`、`ADR-001`），下游阶段原样引用，不重新编号。
5. **自适应深度**（Adaptive depth）：按 Intent 复杂度决定产物详略，简单的事情写简洁，不堆砌模板。
6. **不做计划外行为**（No emergent behavior）：只做当前阶段要求的事，不擅自进入下一阶段，不修改指定范围之外的文件。
7. **Walking skeleton 优先**：第一个 Unit / Bolt 应是最小的可运行端到端切片。

## 3. 生命周期与 Gate（本仓库的看板映射）

| 看板状态 | AI-DLC 阶段 | 产物目录 | 谁审批 |
|---|---|---|---|
| 立项分析（AI） → Go/No-Go | 1.1 意图捕获、1.4 范围、1.6 草图、1.7 立项交接 | `aidlc-docs/intent-<N>/ideation/` | 业务发起人 |
| 需求拆解（AI） → 需求评审 | 2.3 需求分析、2.4 User Stories | `aidlc-docs/intent-<N>/inception/requirements/` | PO |
| 设计与拆分（AI） → 设计&Bolt评审 | 2.6 领域设计、2.7 Unit 拆分、2.9 交付计划 | `aidlc-docs/intent-<N>/inception/design/` | 架构师 + PO |
| Bolt 构建中（AI） → 代码评审 | 3.1 功能设计、3.5 代码生成（按 Unit） | `app/`、`tests/` | 开发负责人 |
| 构建测试 → 上线审批 → 运行反馈 | 3.6–4.7 | CI / production environment | 发布负责人 / 业务 |

- Gate 指令（在 Intent issue 下评论）：`/approve`、`/changes <原因>`、`/reject`（仅 Go/No-Go）、`/accept-as-is`（修订 ≥3 次后）、`/done`。
- 被要求修改（`/changes`）后，AI 会再次运行同一阶段：**在已有产物上修订**，逐条回应修改意见，不要推倒重来。

## 4. 澄清问题文件（questions.md）格式

每个文档阶段在产物目录下维护一个 `questions.md`，格式沿用 AI-DLC 的 `[Answer]:` 约定：

```markdown
## Q1. [PO] 积分有效期如何设定？
背景：有效期影响积分过期逻辑和财务计提。
A. 永久有效
B. 获得后 12 个月过期
C. 每年 12 月 31 日统一清零
X. Other (please specify)

[Answer]:
```

- 每题都是选择题（A/B/C…），**最后一项必须是 `X. Other (please specify)`**；适用时提供 "暂不确定 / 不适用" 选项。
- 标题里用 `[角色]` 标注应由谁回答：`[业务发起人]` `[PO]` `[架构师]` `[开发负责人]` `[发布负责人]`；任何人都可以回答任何问题。
- `[Answer]:` 留空表示未回答；人回答后填写选项字母（多选：`A, C`），选 X 时写明内容。
- 问题要自解释：引用 `FR3` 这类编号时同时写出它的含义；每题给一行背景说明为什么要问。
- **问题编号在整个 Intent 内全局唯一**：上游阶段（如立项分析）已用过 Q1–Q11，本阶段就从 Q12 开始；先查看上游各阶段 `questions.md` 的最大编号再 +1。这样人在 issue 评论里写 `Q12: A` 时不会与其他阶段的问题混淆。
- 修订时：**不要重排、不要重编号**已有问题；人已回答的不要再问；新问题使用下一个未用编号追加在末尾。
- 人也可能在 issue 评论里作答（如 `Q2: B`），收到后把答案写回对应 `[Answer]:`，并注明 `（来自 issue 评论 @用户）`。

## 5. 产物约定

- 产物全部使用**中文**撰写；文件名、ID、代码保持英文。
- 每个 Markdown 产物开头放一个摘要引用块：`> **摘要**：……`（2–4 句），供看板评论自动引用。
- 不确定的内容放在 `## 假设与待确认事项` 小节，每条标 `[假设]` 并指向问题编号（如 `见 Q3`）。
- 设计阶段的 `units.json` 是机器可读文件，Actions 会据此自动创建 Unit issue，必须严格符合 schema：
  ```json
  {"units":[{"id":"U1","title":"积分累积","description":"...","stories":["US1.1"],"depends_on":[],"bolt":1,"complexity":"M","definition_of_done":["..."]}],
   "bolts":[{"bolt":1,"units":["U1"],"goal":"...","definition_of_done":["..."],"walking_skeleton":true}]}
  ```

## 6. 仓库与分支约定（由 runner 负责，AI 不要自己做）

- **生成阶段产物或代码时，不要运行任何 git 命令**（不 commit、不 push、不建分支、不切分支），也不要调用 `gh`。提交、推送、开 PR、更新看板都由 `tools/aidlc.py` 或 GitHub Actions 完成。
- 例外：开发者明确要求“驱动看板”（查看状态、运行下一阶段、push 后继续）时，按 `aidlc-board` skill 调用 `tools/aidlc.py` 和只读的 `gh` 命令。即使在这种情况下，也不要自己执行 `git push`、不要发 `/approve` 等审批指令、不要批准 PR 或部署。
- 文档阶段：只在指定的产物目录 `aidlc-docs/intent-<N>/<stage-dir>/` 内写文件。
- 代码阶段：只在 `app/` 和 `tests/` 内写文件（确需新增依赖时可修改 `requirements.txt`）。
- 产物 PR：分支 `aidlc/intent-<N>/<stage>`，标签 `aidlc:artifact` + `ai-generated`，PR body 含 `AIDLC-Intent: #<N>` 与 `AIDLC-Stage: <stage>`。
- 代码 PR：分支 `aidlc/unit-<M>`，标签 `aidlc:code` + `ai-generated`，PR body 含 `AIDLC-Unit: #<M>` 与 `Closes #<M>`。
- 如果你是被直接指派 issue 的 AI（如 GitHub Copilot coding agent），无法控制分支名时，**PR body 中必须包含上述标记行**。

## 7. 代码约定（会员积分系统 demo）

- 技术栈：Python 3.11+、FastAPI、pytest（`fastapi.testclient.TestClient`）；存储默认用内存或 SQLite（标准库 `sqlite3`），除非设计文档另有决定。
- 代码放 `app/`（入口 `app/main.py` 的 `app = FastAPI(...)`），测试放 `tests/`；保留已有的 `/health` 接口与测试。
- 每个 Unit 的验收标准（`AC*`）都要有对应测试；测试函数的 docstring 或注释里注明覆盖的 `US*` / `AC*` 编号。
- 提交前确保 `pytest -q` 全部通过；不要为了通过测试而删除或跳过测试。
- 不要硬编码密钥、令牌或真实个人信息。

---

上游 AI-DLC 规则原文（awslabs/aidlc-workflows v2.11.5，MIT-0）见 `aidlc/upstream/v2.11.5/`，需要细节时可查阅其中的 stage 定义文件；如与本文件冲突，以本文件为准。
