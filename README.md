# AI-DLC 项目模板（会员积分系统 demo）

这是一个 **GitHub template repository**：用它生成的每个项目仓库，都自带一套按 **AWS AI-DLC（AI-Driven Development Life Cycle）** 运作的工作方式——

- **业务和开发共用一张 GitHub Projects 看板**：看板的列就是 AI-DLC 的关键节点，"🤖 AI 执行"和"👤 人工 Gate"交替出现，一眼看出现在卡在谁身上。
- **AI 负责执行，人负责审批**：AI（本地 Kiro CLI，或 GitHub 上的 Copilot cloud agent）生成需求、设计、代码，并以 PR 的形式提交；人通过 Issue 评论指令 / PR Review / Environment 审批来把关。
- **AI 可替换**：看板、Gate、产物格式与具体 AI 工具无关，Kiro ↔ Copilot 切换只改一个变量。

Demo 产品是 **会员积分系统**（Python FastAPI）。仓库里目前只有骨架（`/health`），功能会在 demo 现场由 AI 按 Unit 逐个生成。

---

## 1. 角色

| 角色 | GitHub team | 在流程中做什么 |
|---|---|---|
| 业务发起人 | `aidlc-business` | 提交 Intent（业务意图）；Go/No-Go 决定；上线后验收（`/done`） |
| PO | `aidlc-po` | 评审需求与 User Stories；与架构师共同评审设计与 Bolt 计划 |
| 架构师 | `aidlc-architects` | 评审领域设计、Unit 拆分、ADR |
| 开发负责人 | `aidlc-dev-leads` | 运行 AI runner；Review AI 生成的代码 PR |
| 发布负责人 | `aidlc-release` | 审批 `production` 环境部署 |
| AI（aidlc-bot / Copilot） | GitHub App `aidlc-bot` | 生成产物和代码、开 PR、更新看板（AI 是 PR 作者，人才能审批） |

## 2. 流程

```
业务提交 Intent ──► 💡 意图池
   开发者运行 runner ──► 🤖 立项分析 ──► 👤 Go/No-Go（业务发起人）
                                   /approve ──► 🤖 需求拆解 ──► 👤 需求评审（PO）
                                                 /approve ──► 🤖 设计与拆分 ──► 👤 设计&Bolt评审（架构师+PO）
   /approve ──► 自动创建 Unit 子 issue（U1/U2/…，排入 Bolt）
   每个 Unit：开发者运行 runner ──► 🤖 Bolt构建中 ──► 👤 代码评审（开发负责人，PR Review）
   合并 ──► 🧪 构建测试 ──► 👤 上线审批（发布负责人，production environment）──► 📈 运行反馈 ──► ✅ 完成
```

| 阶段 | AI-DLC v2.11.5 stage | 产物 |
|---|---|---|
| 立项分析 | 1.1 意图捕获、1.4 范围、1.6 草图、1.7 立项交接 | `aidlc-docs/intent-<N>/ideation/`：`intent-statement.md` `scope-document.md` `initiative-brief.md` `questions.md` |
| 需求拆解 | 2.3 需求分析、2.4 User Stories | `aidlc-docs/intent-<N>/inception/requirements/`：`requirements.md` `stories.md` `questions.md` |
| 设计与拆分 | 2.6 领域设计、2.7 Unit 拆分、2.9 交付计划 | `aidlc-docs/intent-<N>/inception/design/`：`components.md` `decisions.md` `unit-of-work.md` `bolt-plan.md` `units.json` `questions.md` |
| Bolt 构建 | 3.1 功能设计、3.5 代码生成（按 Unit） | `app/` `tests/` |

**Gate 指令**（在 Intent issue 下评论，Action 会校验评论人所在 team）：

| 指令 | 作用 |
|---|---|
| `/approve` | 通过 Gate：合并产物 PR，进入下一阶段（设计评审需要架构师和 PO 都 `/approve`） |
| `/changes <原因>` | 要求修改：回到 AI 阶段、Revision +1；开发者重跑 runner，AI 会读取原因修订 |
| `/reject` | 仅 Go/No-Go：否决并关闭 |
| `/accept-as-is` | 修订 ≥3 次后可用：按现状接受 |
| `/done` | 运行反馈阶段：业务验收完成 |

**澄清问题**：AI 在每个文档阶段生成 `questions.md`（AI-DLC 格式：选择题 + `X. Other` + `[Answer]:`，标题标注由哪个角色回答，如 `## Q1. [PO] …`）。有未回答问题时，看板 *Waiting On* 显示 **❓ Answers**，Intent 带 `needs-answers` 标签。回答方式：在 PR 中编辑 `questions.md`，或在 Intent 下评论 `Q1: B`，然后评论 `/changes 已回答问题` 让 AI 据此修订。

## 3. 准备工作（开发者本机）

```bash
# 1) GitHub CLI（需要 project 权限才能读写看板）
gh auth login
gh auth refresh -s project

# 2) Kiro CLI（使用 Kiro 作为 AI 时需要；使用 Copilot 时可跳过）
kiro-cli login

# 3) Python 环境（runner 会优先使用仓库根目录的 .venv 运行 pytest）
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# 4) AI 身份：GitHub App aidlc-bot（强烈建议）
cp tools/.env.example tools/.env      # 填写 AIDLC_APP_ID 和 AIDLC_APP_KEY_FILE（私钥放仓库外）
set -a; source tools/.env; set +a
```

为什么要配 GitHub App：AI-DLC 要求"AI 产出、人审批"。配置后，runner 用 App 安装令牌以 `aidlc-bot[bot]` 身份提交 commit、push、开 PR、评论和更新看板——PR 作者是 bot，人才能 Approve（GitHub 不允许作者批准自己的 PR）。不配置时 runner 会退回使用你本人的令牌，并给出警告。

仓库需要的 repo variables（由 bootstrap 脚本设置）：`AIDLC_PROJECT_OWNER`、`AIDLC_PROJECT_NUMBER`、`AIDLC_AI_AGENT`（`Kiro` / `Copilot`）。本地也可以用同名环境变量覆盖。

## 4. 命令

```bash
python tools/aidlc.py run <N>        # 按 issue #N 的看板状态执行下一个 AI 阶段
python tools/aidlc.py status <N>     # 查看 issue 在看板上的字段，以及下一步该谁做什么
python tools/aidlc.py finalize <N>   # （Copilot 路径）产物 PR 就绪后，把 Intent 推进到 Gate
python tools/aidlc.py --help
```

`run` 会根据 issue 自动判断要做什么：

| issue | 当前状态 | runner 行为 |
|---|---|---|
| Intent | 意图池 / 立项分析 | 生成立项分析产物 → PR → Go/No-Go |
| Intent | 需求拆解 | 生成需求与 User Stories → PR → 需求评审 |
| Intent | 设计与拆分 | 生成设计、Unit 拆分、Bolt 计划、`units.json`（会校验 schema）→ PR → 设计评审 |
| Unit | Bolt构建中 | 从 main 开分支 `aidlc/unit-<M>`，AI 写代码和测试 → 本地 `pytest -q` → 代码 PR（测试失败则为 draft） |
| 任意 | Gate 状态 | 不调用 AI，打印需要谁审批、用什么指令 |

一次 `run` 的完整动作：看板置为 🤖（Waiting On = AI）→ 切到阶段分支（修订时复用已有分支/PR）→ AI 生成 → 校验必需文件（不全会让 AI 自动修复一次）→ 只提交允许目录内的改动 → push → 创建/更新 PR（带 `AIDLC-Intent` / `AIDLC-Stage` 或 `AIDLC-Unit` / `Closes` 标记和标签）→ 看板置为 👤 Gate（有未答问题则 Waiting On = Answers）、Approver Role、Artifact 链接 → 在 Intent 上评论摘要、问题清单和 PR 链接。

修订（`/changes` 之后）：runner 会把上次运行之后 issue 里的 `/changes` 原因、对问题的回答（代码阶段还包括 PR Review 意见）作为修订意见交给 AI，并在已有分支和 PR 上继续。

演练选项：

```bash
python tools/aidlc.py run 1 --dry-run                          # 读取真实 issue，只打印 prompt 和计划执行的 gh/git 操作
python tools/aidlc.py run 1 --dry-run --offline                # 完全离线，用假的 Intent
python tools/aidlc.py run 1 --offline --fake-status design_ai  # 离线演练设计阶段（含一次模拟的 /changes 修订）
python tools/aidlc.py run 7 --offline --fake-kind unit         # 离线演练 Unit 代码生成
```

其他选项：`--timeout <分钟>`（Kiro 单次超时，默认 30）、`--kiro-model <model>`、`--agent kiro|copilot`。

### 在 IDE 里用自然语言驱动（`aidlc-board` skill）

仓库自带 Agent Skill `aidlc-board`，Kiro（IDE 与 CLI）和 GitHub Copilot（VS Code 等的 agent mode、Copilot CLI）都会自动加载。开发者不用记命令，直接对 AI 说：

- “Intent #1 现在到哪一步了？各个 Unit 呢？”
- “跑 Intent #1 的下一阶段” / “为 Unit #8 生成代码”
- “push 完了，继续”（手动推送模式下执行 `publish`）
- “把 #8 交给 Copilot”

skill 会先用 `status` 和 sub-issue 列表确认看板状态（**以看板为准，不依据本地 git 分支**），再调用 `tools/aidlc.py`；遇到人工 Gate、手动推送时会停下来告诉你该谁做什么。它不会替人发 `/approve`、批准 PR 或部署，也不会执行 `git push --no-verify`。

在 Kiro 中也可以用 `/aidlc-board` 斜杠命令显式调用。

## 5. 切换 AI：Kiro ↔ Copilot

| | Kiro CLI（开发者本机） | GitHub Copilot cloud agent（GHEC + Copilot Business/Enterprise） |
|---|---|---|
| 设置 | repo variable `AIDLC_AI_AGENT=Kiro` | `AIDLC_AI_AGENT=Copilot`（或单次 `--agent copilot`） |
| AI 在哪里跑 | 开发者本机：`kiro-cli chat --no-interactive --trust-all-tools --trust-workspace "<prompt>"` | GitHub 上的 Copilot coding agent |
| `run <N>` 做什么 | 调 Kiro 生成 → runner 提交、开 PR、推进看板 | 把看板置为 🤖、AI Agent=Copilot，在 issue 上贴出完整的阶段任务说明（含必须写进 PR 的标记行），然后 `gh issue edit <N> --add-assignee @copilot` |
| 之后 | 自动进入 Gate | 文档阶段：Copilot 开好 PR 后运行 `python tools/aidlc.py finalize <N>`（补标记/标签、统计问题、推进到 Gate、评论摘要）；代码阶段：`code-pr.yml` 自动推进到代码评审 |
| AI 规则 | `.kiro/steering/aidlc.md` | `AGENTS.md`、`.github/copilot-instructions.md` |

`--agent copilot` 路径适用于 **GitHub Enterprise Cloud + Copilot** 环境：需要组织开通 Copilot coding agent，且执行 runner 的人有 Copilot 许可（指派 Copilot 使用本人令牌）。注意 Copilot 会自己决定分支名（通常是 `copilot/…`），所以 runner 要求它在 PR 描述里写入 `AIDLC-Intent: #N` / `AIDLC-Stage: <stage>`（或 `AIDLC-Unit: #M` / `Closes #M`）标记；`finalize` 按标记查找 PR，也可以 `--pr <编号>` 指定。

> **安全提示**：Kiro 路径以 `--trust-all-tools --trust-workspace` 非交互方式运行，AI 可以在仓库工作目录内执行任意工具和命令。请只在专用的开发机 / 容器中、对可信的 Intent 内容运行 runner，不要在存放其他凭据的机器上运行；runner 只会提交允许目录（`aidlc-docs/`、`app/`、`tests/`、`requirements.txt`）内的改动，所有改动仍需经过人工 Gate。
>
> 说明：GitHub Models（`actions/ai-inference` + `models: read`）已于 2026-07-30 退役，本模板不使用它；AI 由本地 Kiro CLI 或 Copilot cloud agent 提供。

## 6. AI 规则

- 单一来源：`aidlc/rules/aidlc-core.md`（AI-DLC 原则精简版 + 本仓库约定：人在回路、先提问再假设、产物位置、分支与 PR 标记、AI 不运行 git）。
- 生成：`python tools/sync_ai_rules.py` → `.kiro/steering/aidlc.md`（`inclusion: always`）、`AGENTS.md`、`.github/copilot-instructions.md`。CI 可用 `--check` 检查是否最新。
- Agent Skills：源文件 `aidlc/skills/<name>/SKILL.md`，同一脚本生成到 `.kiro/skills/`（Kiro）和 `.agents/skills/`（GitHub Copilot、Kiro CLI）。
- 各阶段 prompt：`tools/prompts/{ideation,requirements,design,code}.md`（问题格式见 `_questions-format.md`）。
- 上游原文：`aidlc/upstream/v2.11.5/`（`awslabs/aidlc-workflows` v2.11.5 部分文件的原样副本，MIT-0 许可）。

## 7. 目录

```
.github/                 Issue 表单、CODEOWNERS、Actions（intake / gate-command / code-pr / ci / deploy）、看板配置副本
.kiro/steering/          Kiro 规则（生成）
.kiro/skills/  .agents/skills/   aidlc-board Agent Skill（生成）
AGENTS.md                通用 AI agent 规则（生成）
aidlc/rules/             AI 规则单一来源
aidlc/skills/            Agent Skills 单一来源
aidlc/upstream/v2.11.5/  上游 AI-DLC 规则原文
aidlc-docs/              AI-DLC 产物（每个 Intent 一个目录）
app/  tests/             会员积分系统代码与测试
tools/aidlc.py           本地 AI runner
tools/prompts/           阶段 prompt 模板
tools/sync_ai_rules.py   AI 规则生成脚本
```

## 8. 本地运行应用

```bash
.venv/bin/uvicorn app.main:app --reload     # http://127.0.0.1:8000/health ，接口文档 /docs
.venv/bin/pytest -q
```
