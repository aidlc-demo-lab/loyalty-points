---
name: aidlc-board
description: Drive the AI-DLC board for this repository - check where an Intent or Unit is on the GitHub Projects board, run the next AI stage (ideation, requirements, design, or code) with tools/aidlc.py, publish after a manual git push, or hand a stage to GitHub Copilot. Use when the user says things like "跑 Intent #1 的下一阶段", "#7 现在到哪一步了", "生成需求/设计/代码", "push 完了，继续", "交给 Copilot", "run the next AI-DLC stage", or "aidlc status".
license: MIT-0
metadata:
  version: "1.0.0"
  requires: "python3, gh (logged in), kiro-cli or GitHub Copilot"
---
<!-- 本文件由 tools/sync_ai_rules.py 从 aidlc/skills/aidlc-board/SKILL.md 生成，请勿直接修改。 -->

# AI-DLC 看板执行助手

本仓库按 AI-DLC 运作：**人发起、AI 执行、人审批**。看板状态由 GitHub Actions 和执行脚本 `tools/aidlc.py` 维护，审批由对应角色在 GitHub 上完成。你的职责是替开发者**按正确顺序调用执行脚本、解释看板状态、在需要人操作时停下来**，而不是替人做决定。

## 必须遵守

1. **不替人审批**：永远不要在 issue 上发 `/approve`、`/changes`、`/reject`、`/accept-as-is`、`/done`，也不要批准 PR 或部署。这些是人的 Gate；你只告诉用户该由哪个角色做、在哪里做。
2. **不绕过推送检查**：不要使用 `git push --no-verify`，不要修改 git hooks。手动推送模式下，push 由用户本人执行。
3. **不改 Gate 逻辑**：不修改 `.github/workflows/`、`.github/aidlc/`、`.github/CODEOWNERS`、`tools/aidlc.py`。平台改动要另开 PR 由架构师评审。
4. **不手工改 AI 产物**：`aidlc-docs/` 下的产物和 `app/`、`tests/` 下的代码由执行脚本调用 AI 生成；用户要求修订时，让他在 Intent 上评论 `/changes <意见>`（或在代码 PR 上 Request changes），再重新运行本流程。
5. **长任务要等完**：`run` 会调用 AI 生成产物，通常需要数分钟。在后台运行并等待结束，不要中途重复启动。

## 准备（每个会话做一次）

在仓库根目录执行：

```bash
gh auth status                      # 需要已登录，且有 repo、project 权限
test -f tools/.env && set -a && source tools/.env && set +a
```

`tools/.env`（不提交，见 `tools/.env.example`）通常包含：

- `AIDLC_APP_ID`、`AIDLC_APP_KEY_FILE`：AI 以 GitHub App bot 身份提交和开 PR。缺失时脚本会退回用户本人身份，并提示“用户将无法批准自己的 PR”，此时先提醒用户补齐。
- `AIDLC_PUSH_MODE=manual`：手动推送模式（企业要求人工确认 push 时使用）。

## 标准流程

### 1. 先看状态

**进度的事实来源是看板，不是本地 git。** 开发者本地的分支可能落后于 GitHub：产物 PR 由 bot 在 Gate 通过后合并、代码 PR 由开发负责人合并，这些都发生在远端。判断进度只用 `status` 和 sub-issue 列表；需要读产物或代码时，先 `git fetch origin`，再读 `origin/main` 上的文件。不要根据本地分支是否存在、本地 main 上有没有某个文件来推断阶段。

```bash
python3 tools/aidlc.py status <N>
```

根据输出向用户说明：这张卡片在哪一列、在等 AI 还是等人、等哪个角色。对照下表决定下一步：

| 当前 Status | 下一步 |
|---|---|
| 💡 意图池 / 🤖 立项分析 | `run <N>`：AI 生成立项分析 |
| 🤖 需求拆解 | `run <N>`：AI 生成需求与用户故事 |
| 🤖 设计与拆分 | `run <N>`：AI 生成设计、Unit 拆分和 Bolt 计划 |
| 🤖 Bolt构建中（Unit） | `run <M>`：AI 为该 Unit 生成代码和测试 |
| 👤 Go/No-Go | 等业务发起人在 Intent 下评论 `/approve` 或 `/changes` |
| 👤 需求评审 | 等 PO 评论 |
| 👤 设计&Bolt评审 | 等架构师和 PO **都** `/approve` |
| 👤 代码评审 | 等开发负责人在代码 PR 上 Review |
| 👤 上线审批 | 等发布负责人在 Actions 中审批 production 部署 |
| 📈 运行反馈 | 等业务方验收（`/done`）或提交 Incident |

Intent 处于 🤖 Bolt构建中 或更后面的列时，进度取决于它下面的 Unit。先列出全部子 issue，再对未关闭的 Unit 逐个运行 `status`，不要只凭 Intent 的状态推断 Unit 的进度：

```bash
gh api "repos/{owner}/{repo}/issues/<N>/sub_issues" --jq '.[] | "#\(.number) \(.state) \(.title)"'
```

已通过 Gate 的产物都已合并到默认分支，查看产物时以 `origin/main` 上的 `aidlc-docs/intent-<N>/` 为准；`aidlc/intent-<N>/<stage>` 分支只在 Gate 通过前存在。

如果 `Waiting On` 是 **❓ Answers**，说明 AI 提了澄清问题还没回答：把 `questions.md` 里未回答的问题和对应角色列给用户，请他们在 Intent 下以 `Q12: A` 的格式回答，然后评论 `/changes 已回答问题` 让 AI 修订。

### 2. 运行 AI 阶段

用户需要先预览时：

```bash
python3 tools/aidlc.py run <N> --dry-run
```

正式执行（在后台运行，等待结束）：

```bash
python3 tools/aidlc.py run <N>
```

脚本会把卡片切到对应的 🤖 列、调用 AI、校验必需文件、以 bot 身份提交，再开 PR 并把卡片推进到 👤 Gate 列。

### 3. 手动推送模式

手动推送之后、`publish` 之前，看板状态还没有变化（仍在 🤖 列），单看看板无法区分“尚未生成”和“已生成、等待发布”。所以用户说“push 完了”“继续”时，**先运行 `status <N>`**：输出中出现“下一步（待发布）”就直接执行 `publish <N>`，不要再运行 `run`（脚本也会拒绝重复生成）。

如果输出中出现 `⏸  需要你执行 push`，**停下来**，把脚本打印的命令原样告诉用户：

```bash
git push -u origin <分支名>
```

等用户明确说已经推送后，再执行：

```bash
python3 tools/aidlc.py publish <N>
```

### 4. 交给 Copilot（可选）

仓库变量 `AIDLC_AI_AGENT=Copilot` 时，或用户要求时：

```bash
python3 tools/aidlc.py run <N> --agent copilot     # 在 issue 上贴任务说明并指派 @copilot
python3 tools/aidlc.py finalize <N>                # Copilot 开好产物 PR 后，补标记并推进到 Gate
```

不要直接在 issue 侧栏指派 Copilot，否则 Copilot 拿不到任务说明，自动化无法识别它的 PR。

### 5. 汇报结果

执行结束后用 3–5 行告诉用户：

- 产物 PR 或代码 PR 的链接；
- 卡片现在所在的列；
- 有几个待回答的问题、分别由哪个角色回答；
- 下一步由谁、在哪里、做什么（例如“请 PO 在 Intent #1 下回答 Q12–Q17 后评论 /approve”）。

## 常见问题

| 现象 | 处理 |
|---|---|
| `工作区有未提交的改动` | 让用户先 commit 或 stash，不要替用户丢弃改动 |
| `缺少 AIDLC_PROJECT_OWNER / AIDLC_PROJECT_NUMBER` | 仓库可能还没用 bootstrap 初始化，提示联系平台管理员运行 `new_project.py` |
| `找不到 Project …（gh 令牌需要 project 权限）` | 让用户执行 `gh auth refresh -h github.com -s project` |
| App 令牌 401/403 | 检查 `AIDLC_APP_ID`、`AIDLC_APP_KEY_FILE` 路径，以及 App 是否安装到当前组织 |
| `远端分支还不是本地提交` | 手动推送尚未完成，提醒用户执行脚本打印的 `git push` 命令 |
| pytest 失败、PR 为草稿 | 把失败摘要告诉开发负责人；修复方式是在 PR 上 Request changes 后重新 `run <M>` |
| 卡片在 👤 列却想继续 | 说明需要哪个角色审批，不要尝试绕过 |
