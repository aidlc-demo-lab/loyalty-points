'use strict';
/**
 * code-pr.yml 的处理逻辑：AI 生成的代码 PR（正文含 "AIDLC-Unit: #M"）驱动 Unit 卡片流转。
 *
 *   PR opened / reopened / ready_for_review（非草稿） → Unit：Status=gate_code（Waiting On=Human，Approver=dev_leads）
 *   Review = changes_requested                        → Unit：Status=build_ai（Waiting On=AI），Revision+1，Gate Decision=Changes Requested
 *   Review = approved                                 → Unit：Gate Decision=Approved
 *   PR merged                                         → Unit：Status=test；父 Intent 的全部 Unit 完成 → Intent：Status=test
 */
const lib = require('../lib.js');

module.exports = async ({ github, context, core }) => {
  const aidlc = lib.create({ github, context, core });
  const pr = context.payload.pull_request;
  const { unit: M } = aidlc.parseMarkers(pr.body || '');
  if (!M) {
    core.info(`PR #${pr.number} 正文中没有 AIDLC-Unit 标记，跳过`);
    return;
  }
  const unit = await aidlc.getIssue(M);
  if (aidlc.issueKind(aidlc.labelNamesOf(unit), unit.type && unit.type.name) !== 'unit') {
    core.warning(`#${M} 不是 Unit issue（缺少 aidlc:unit 标签），跳过`);
    return;
  }
  const itemId = await aidlc.findOrAddItem(unit.node_id);
  const event = context.eventName;
  const action = context.payload.action;
  core.info(`事件 ${event}.${action}：PR #${pr.number} → Unit #${M}`);

  if (event === 'pull_request') {
    if (['opened', 'reopened', 'ready_for_review'].includes(action)) {
      if (pr.draft) {
        core.info('草稿 PR，等 ready_for_review 再流转');
        return;
      }
      await aidlc.setStatus(itemId, 'gate_code');
      return;
    }
    if (action === 'closed') {
      if (!pr.merged) {
        core.info('PR 关闭但未合并，看板不变');
        return;
      }
      const r = await aidlc.handleUnitMerged(M);
      if (r.parent) {
        const msg = r.intentMoved
          ? `🧪 Unit #${M} 的代码 PR #${pr.number} 已合并。本 Intent 的全部 Unit 均已完成，进入「${aidlc.statusDef('test').name}」，等待上线流程。`
          : `🧪 Unit #${M} 的代码 PR #${pr.number} 已合并。${r.pending.length ? `仍在进行中的 Unit：${r.pending.map((n) => `#${n}`).join(' ')}` : ''}`;
        await aidlc.comment(r.parent.number, msg);
      }
      return;
    }
  }

  if (event === 'pull_request_review' && action === 'submitted') {
    const state = String(context.payload.review.state || '').toLowerCase();
    if (state === 'changes_requested') {
      const values = await aidlc.getItemValues(itemId);
      const revision = Number(aidlc.valueOf(values, 'revision') || 0);
      await aidlc.setStatus(itemId, 'build_ai');
      await aidlc.setField(itemId, 'revision', revision + 1);
      await aidlc.setField(itemId, 'gate_decision', 'Changes Requested');
      await aidlc.comment(M, `🔁 @${context.payload.review.user.login} 在 PR #${pr.number} 要求修改（Revision #${revision + 1}）。\n\n`
        + `**下一步**：开发者在 IDE 中对 AI 说「按 Review 意见修订 Unit #${M}」（\`aidlc-board\` skill；也可直接运行 \`python3 tools/aidlc.py run ${M}\`），AI 将根据 Review 意见修订代码并更新 PR。`);
    } else if (state === 'approved') {
      await aidlc.setField(itemId, 'gate_decision', 'Approved');
    } else {
      core.info(`Review 状态 ${state}，看板不变`);
    }
  }
};
