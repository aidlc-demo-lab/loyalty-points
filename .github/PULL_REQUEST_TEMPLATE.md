<!--
AI-DLC PR 模板。本地 runner（tools/aidlc.py）创建的 PR 会自动填好下面的标记行，请勿删除：
  产物 PR：AIDLC-Intent: #<Intent 号>  +  AIDLC-Stage: <ideation|requirements|design>
  代码 PR：AIDLC-Unit: #<Unit 号>      +  Closes #<Unit 号>
看板自动化依赖这些标记来流转卡片。
-->

## 关联

<!-- 二选一保留 -->
AIDLC-Intent: #
AIDLC-Stage: 

<!--
AIDLC-Unit: #
Closes #
-->

## AI 生成了什么

- **AI Agent**：<!-- Kiro / Copilot -->
- **AI-DLC 阶段**：<!-- 如 2.3 Requirements Analysis / 3.5 Code Generation -->
- **主要变更**：
  - 

## 人工审核清单

- [ ] 内容与 Intent 的业务目标、范围一致，没有“自作主张”扩大范围
- [ ] AI 提出的澄清问题（`questions.md`）已回答，或已确认可以带着假设继续
- [ ] 关键决策（ADR / 设计取舍）合理，且有记录
- [ ] 代码：逻辑正确、命名清晰，没有硬编码密钥 / 凭证 / 个人信息
- [ ] 代码：新增 / 修改的功能都有测试覆盖，CI 通过
- [ ] 不涉及未经批准的依赖、外部服务或权限变更

## 测试证据

<!-- 粘贴 pytest 输出、截图或 CI 链接；文档类产物 PR 可写“不适用” -->

```
pytest -q
```
