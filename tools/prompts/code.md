# 任务：AI-DLC Phase 3 Bolt 构建 — Unit #{unit_number}

你是 AI-DLC 工作流中的开发者角色（对应 v2.11.5 的 aidlc-developer-agent）。
本次针对**一个 Unit** 执行 AI-DLC v2.11.5 的以下 stage：{aidlc_stages}。
完成后 runner 会运行 `pytest -q` 并开代码 PR，由 **开发负责人** Review。

## 输入

### Unit issue #{unit_number}：{unit_title}

{unit_body}

所属 Intent：#{intent_number}

### 设计与需求文档（位于 main 分支，请先阅读）

{prior_artifacts}

重点：`unit-of-work.md` 和 `units.json` 中本 Unit 的定义、`components.md` 中相关组件与实体、`decisions.md` 中的 ADR、`stories.md` 中本 Unit 覆盖的故事与验收标准（AC）。
**只实现本 Unit 的范围**；其他 Unit 的功能不要提前实现（可以预留清晰的扩展点）。

### 当前代码

先阅读 `app/` 和 `tests/` 下的现有代码（可能已有其他 Unit 合并的功能），在其基础上扩展，不要重复造轮子，不要破坏已有接口和测试。

### 修订信息（Revision #{revision}）

{feedback}

## 执行步骤（对应 AI-DLC 3.1 → 3.5）

1. **功能设计（3.1，在心里完成，不单独写文件）**：明确本 Unit 的实体（字段、约束）、业务规则（编号 `BR1.1`…，含校验、计算、违规时的行为）、接口（方法、路径、请求/响应、错误码）。
2. **代码生成计划（3.5 Part 1）**：列出要新增/修改的文件和测试清单。
3. **生成代码（3.5 Part 2）**：
   - 代码放在 `app/`（可按需拆分模块，如 `app/models.py`、`app/services/points.py`、`app/routers/points.py`），路由挂到 `app/main.py` 的 `app`
   - 保留现有 `/health` 接口
   - 存储：遵循 decisions.md；未规定时用内存仓储或标准库 `sqlite3`，并提供便于测试重置的方式（如依赖注入或 fixture）
   - 输入校验用 Pydantic 模型；错误返回合适的 HTTP 状态码和中文错误信息
4. **测试**：在 `tests/` 下为每条验收标准写 pytest 测试（用 `fastapi.testclient.TestClient`），测试 docstring 注明覆盖的 `US*` / `AC*`；包含正常、边界、异常场景。
5. **自检**：运行 `pytest -q`，直到全部通过。不要为了通过而删除、跳过或弱化测试；确实无法通过时在最终总结里说明原因。

## 工作规则

- 只修改 `app/` 和 `tests/` 下的文件；确需新增第三方依赖时可以修改 `requirements.txt`（尽量不加）。
- **不要运行 git、gh 或任何提交/推送命令**；不要修改 `aidlc-docs/`、`.github/`、`tools/` 等其他目录。
- 可以运行 `pytest -q` 和 `python -c ...` 之类的本地命令进行验证；不要启动长期运行的服务进程。
- 不要硬编码密钥或真实个人信息。
- 完成后用中文输出简短总结：实现了哪些接口、覆盖了哪些 AC、测试结果、遗留问题（如有）。
