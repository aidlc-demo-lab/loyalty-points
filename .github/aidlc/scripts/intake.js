'use strict';
/**
 * intake.yml 的处理逻辑：新 Intent / Incident issue → 加入 Project 并设置初始字段。
 *
 * Intent：Status=intake（同时 Phase=Ideation、Waiting On=Human、Approver Role=business）、
 *         AI Agent=repo 变量 AIDLC_AI_AGENT、Revision=0；
 *         另外（可选）从表单解析 Target Date（约束与截止日期中的 YYYY-MM-DD）和 Business Value（优先级）。
 * Incident：Status=operate（Phase=Operation、Waiting On=Human）；如填写了关联 Intent，挂为其 sub-issue。
 *
 * 幂等：issue 已在 Project 中且已有 Status 时直接跳过（opened 与 labeled 两个事件都会触发本脚本）。
 */
const lib = require('../lib.js');

// Issue 表单里的字段标题（与 .github/ISSUE_TEMPLATE/*.yml 的 label 保持一致）
const FORM = {
  deadline: '约束与截止日期',
  priority: '优先级',
  relatedIntent: '关联 Intent',
};

module.exports = async ({ github, context, core }) => {
  const aidlc = lib.create({ github, context, core });
  const issue = context.payload.issue;
  const labels = aidlc.labelNamesOf(issue);
  const kind = aidlc.issueKind(labels, issue.type && issue.type.name);

  if (context.payload.action === 'labeled') {
    const added = context.payload.label && context.payload.label.name;
    if (!['aidlc:intent', 'aidlc:incident'].includes(added)) {
      core.info(`新增标签 ${added} 与 intake 无关，跳过`);
      return;
    }
  }
  if (kind !== 'intent' && kind !== 'incident') {
    core.info(`#${issue.number} 不是 Intent/Incident，跳过`);
    return;
  }

  const existing = await aidlc.findItem(issue.node_id);
  if (existing && (await aidlc.getStatusKey(existing))) {
    core.info(`#${issue.number} 已在看板中且已有 Status，跳过（幂等）`);
    return;
  }
  const itemId = existing || (await aidlc.findOrAddItem(issue.node_id));
  const project = await aidlc.getProject();
  const form = aidlc.parseIssueForm(issue.body);

  if (kind === 'intent') {
    await aidlc.setStatus(itemId, 'intake');
    const agent = process.env.AIDLC_AI_AGENT;
    if (agent) await aidlc.setField(itemId, 'ai_agent', agent);
    else core.warning('未设置 repo variable AIDLC_AI_AGENT，跳过 AI Agent 字段');
    await aidlc.setField(itemId, 'revision', 0);

    // 可选字段：失败不影响主流程
    const targetDate = aidlc.extractDate(form[FORM.deadline]);
    const value = aidlc.priorityToBusinessValue(form[FORM.priority]);
    try {
      if (targetDate) await aidlc.setField(itemId, 'target_date', targetDate);
      if (value) await aidlc.setField(itemId, 'business_value', value);
    } catch (e) {
      core.warning(`设置 Target Date / Business Value 失败：${e.message}`);
    }

    const intake = aidlc.statusDef('intake');
    await aidlc.comment(issue.number, [
      `### 👋 已收到您的业务意图（Intent #${issue.number}）`,
      '',
      `卡片已加入看板 [${project.title}](${project.url})，当前位于「${intake.name}」。`,
      '',
      '**接下来会发生什么**',
      `1. 开发者在 IDE 中对 AI 说「跑 Intent #${issue.number} 的下一阶段」（\`aidlc-board\` skill；也可直接运行 \`python3 tools/aidlc.py run ${issue.number}\`），AI 会生成立项分析（意图陈述、范围、立项简报），并可能提出澄清问题。`,
      '2. AI 提交产物 PR 后，卡片进入「👤 Go/No-Go」，请业务发起人阅读产物后在**本 issue** 下评论：',
      '   - `/approve` 同意立项　·　`/changes <修改意见>` 要求修改　·　`/reject` 否决',
      '3. 后续的需求评审、设计评审也都在本 issue 下用同样的指令完成，全程留痕。',
      '',
      targetDate ? `已识别目标日期 **${targetDate}**，写入看板 Target Date。` : '提示：在「约束与截止日期」中写上 `YYYY-MM-DD` 格式的日期，可自动填入看板 Target Date。',
    ].join('\n'));
    return;
  }

  // Incident
  await aidlc.setStatus(itemId, 'operate');
  const intentNumber = aidlc.extractIssueNumber(form[FORM.relatedIntent]);
  let linked = '';
  if (intentNumber && intentNumber !== issue.number) {
    try {
      const intent = await aidlc.getIssue(intentNumber);
      if (aidlc.issueKind(aidlc.labelNamesOf(intent), intent.type && intent.type.name) === 'intent') {
        await aidlc.addSubIssue(intentNumber, issue.id);
        linked = `已挂到 Intent #${intentNumber} 下（sub-issue）。`;
      } else {
        linked = `#${intentNumber} 不是 Intent，未建立父子关系。`;
      }
    } catch (e) {
      core.warning(`关联 Intent #${intentNumber} 失败：${e.message}`);
      linked = `关联 Intent #${intentNumber} 失败：${e.message}`;
    }
  }
  await aidlc.comment(issue.number, [
    `### 🚨 运行期事件已登记（#${issue.number}）`,
    '',
    `已加入看板 [${project.title}](${project.url})，位于「${aidlc.statusDef('operate').name}」。${linked}`,
    '',
    '如需改功能/加需求，请基于本事件新建一个 Intent（AI-DLC 反馈闭环：Operation → 新 Intent）。',
  ].join('\n'));
};
