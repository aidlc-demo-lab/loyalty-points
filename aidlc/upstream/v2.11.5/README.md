# 上游 AI-DLC 规则（锁版本 v2.11.5，仅供参考）

本目录是 [`awslabs/aidlc-workflows`](https://github.com/awslabs/aidlc-workflows) 在 tag **v2.11.5**
（commit `30d674ed196c7051222130ce344bf513c82eff2b`，2026-11-25）下部分文件的**原样副本**，未做任何修改。

| 本目录路径 | 上游路径 | 用途 |
|---|---|---|
| `core/knowledge/aidlc-shared/ai-dlc-principles.md` | 同名 | AI-DLC v2 核心原则 |
| `core/aidlc-common/protocols/stage-protocol.md` | 同名 | Stage 通用协议（问题文件格式、`[Answer]:`、Gate、修订循环） |
| `core/aidlc-common/stages/ideation/{intent-capture,scope-definition,rough-mockups,approval-handoff}.md` | 同名 | 1.1 / 1.4 / 1.6 / 1.7 |
| `core/aidlc-common/stages/inception/{requirements-analysis,user-stories}.md` | 同名 | 2.3 / 2.4 |
| `core/aidlc-common/stages/inception/{domain-design,units-generation,delivery-planning}.md` | 同名 | 2.6 / 2.7 / 2.9 |
| `core/aidlc-common/stages/construction/{functional-design,code-generation}.md` | 同名 | 3.1 / 3.5 |

## 许可证

上游仓库采用 **MIT No Attribution (MIT-0)** 许可证（见本目录 `LICENSE`），允许复制、修改、再分发，无署名要求；此处仍保留原 LICENSE 文件和来源说明。

## 本仓库如何使用这些文件

- 上游文件是为 AI-DLC 自带引擎（`bun` 工具、`aidlc-state.md`、audit hook 等）编写的，**本 demo 不运行上游引擎**，
  因此这些文件不直接作为 AI 规则加载，只作为：
  1. `aidlc/rules/aidlc-core.md`（本仓库的精简规则，单一事实来源）的依据；
  2. `tools/prompts/*.md` 各阶段 prompt 的依据（产物名、问题主题、格式）；
  3. 人工查阅/讲解时的原文出处。
- 升级上游版本：在新目录 `aidlc/upstream/<新tag>/` 放置新版文件，对照 diff 更新 `aidlc/rules/aidlc-core.md` 与 prompts，然后运行 `python tools/sync_ai_rules.py`。
