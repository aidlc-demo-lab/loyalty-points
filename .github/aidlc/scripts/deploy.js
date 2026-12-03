'use strict';
/**
 * deploy.yml 的处理逻辑。
 *
 * prepare(): 部署前
 *   1. 先补做本次 push 关联的代码 PR 合并处理（Unit → test 等）。原因：code-pr.yml 与 deploy.yml 由同一次合并同时触发，
 *      这里调用同一个幂等、只向前推进的 handleUnitMerged，避免竞态导致漏掉本次合并的 Unit。
 *   2. 本仓库所有 Status=test 的 Intent/Unit → gate_release（Waiting On=Human，Approver=release）。
 *   3. 输出 items（JSON）给后续 job。
 *
 * post(): 部署后（无论成功与否都会运行）
 *   成功：Intent → operate（Waiting On=Human，Approver=business）；Unit → done；在受影响的 Intent 上评论部署记录。
 *   失败/被拒绝/取消：仍处于 gate_release 的 item 退回 test，等下一次部署；在 Intent 上评论说明。
 */
const lib = require('../lib.js');

async function prepare({ github, context, core }) {
  const aidlc = lib.create({ github, context, core });
  const { owner, repo } = context.repo;

  // 1. 本次 push 关联的已合并代码 PR
  try {
    const prs = await github.rest.repos.listPullRequestsAssociatedWithCommit({ owner, repo, commit_sha: context.sha });
    for (const pr of prs.data) {
      if (!pr.merged_at) continue;
      const { unit } = aidlc.parseMarkers(pr.body || '');
      if (unit) {
        core.info(`本次 push 包含 Unit #${unit} 的代码 PR #${pr.number}，同步看板`);
        await aidlc.handleUnitMerged(unit);
      }
    }
  } catch (e) {
    core.warning(`同步本次合并的 Unit 失败（不影响部署）：${e.message}`);
  }

  // 2. Status=test → gate_release
  const items = (await aidlc.listItemsByStatus('test')).filter((i) => i.kind === 'intent' || i.kind === 'unit');
  for (const it of items) {
    core.info(`#${it.number} ${it.title}（${it.kind}）→ gate_release`);
    await aidlc.setStatus(it.itemId, 'gate_release');
  }
  const payload = items.map(({ itemId, number, title, kind, url }) => ({ itemId, number, title, kind, url }));
  core.setOutput('items', JSON.stringify(payload));
  core.setOutput('count', String(payload.length));

  await core.summary
    .addHeading('AI-DLC 上线审批准备', 3)
    .addRaw(payload.length ? `以下 ${payload.length} 个卡片进入「${aidlc.statusDef('gate_release').name}」，等待发布负责人审批 production 环境：` : '本次没有处于「构建测试」的卡片，仅部署代码。', true)
    .addList(payload.map((i) => `#${i.number} ${i.title}（${i.kind}）`))
    .write();
}

async function post({ github, context, core }) {
  const aidlc = lib.create({ github, context, core });
  const { owner, repo } = context.repo;
  const items = JSON.parse(process.env.AIDLC_ITEMS || '[]');
  const ok = process.env.DEPLOY_RESULT === 'success';
  const health = process.env.DEPLOY_HEALTH || '';
  const runUrl = `${context.serverUrl}/${owner}/${repo}/actions/runs/${context.runId}`;
  const sha = context.sha;
  const now = aidlc.formatTime();

  let approvers = [];
  try {
    approvers = JSON.parse(process.env.DEPLOY_APPROVALS || '[]')
      .filter((a) => a.state === 'approved')
      .map((a) => `@${a.user.login}${a.comment ? `（${a.comment}）` : ''}`);
  } catch (e) { /* ignore */ }

  // 受影响的 Intent：列表中的 Intent + 列表中 Unit 的父 Intent
  const affected = new Map(); // intentNumber -> { intent?: item, units: [item] }
  const bucket = (n) => {
    if (!affected.has(n)) affected.set(n, { intent: null, units: [] });
    return affected.get(n);
  };
  for (const it of items) {
    if (it.kind === 'intent') bucket(it.number).intent = it;
    if (it.kind === 'unit') {
      const parent = await aidlc.getParentIssue(it.number);
      if (parent) bucket(parent.number).units.push(it);
      else core.warning(`Unit #${it.number} 没有父 Intent`);
    }
  }

  for (const it of items) {
    const current = await aidlc.getStatusKey(it.itemId);
    if (current !== 'gate_release') {
      core.info(`#${it.number} 当前状态 ${current}（已被其他流程修改），跳过`);
      continue;
    }
    if (ok) await aidlc.setStatus(it.itemId, it.kind === 'intent' ? 'operate' : 'done');
    else await aidlc.setStatus(it.itemId, 'test');
  }

  const shortSha = sha.slice(0, 7);
  for (const [n, info] of affected) {
    const unitsLine = info.units.length ? info.units.map((u) => `#${u.number} ${u.title}`).join('<br>') : '—';
    const body = ok
      ? [
        '### 🚀 部署记录（production · 模拟部署）',
        '',
        '| 项目 | 内容 |',
        '|---|---|',
        '| 结果 | ✅ 成功 |',
        `| 时间 | ${now} |`,
        `| 版本 | [\`${shortSha}\`](${context.serverUrl}/${owner}/${repo}/commit/${sha}) |`,
        `| 审批人 | ${approvers.join('、') || '—'} |`,
        `| 本次上线的 Unit | ${unitsLine} |`,
        `| 冒烟测试 | \`GET /health\` → \`${health.replace(/\|/g, '\\|') || '—'}\` |`,
        `| 运行日志 | [Actions run](${runUrl}) |`,
        '',
        info.intent
          ? `本 Intent 进入「${aidlc.statusDef('operate').name}」。请业务发起人验收运行效果：验收通过后在本 issue 评论 \`/done\`；发现问题请提 Incident。`
          : '本 Intent 还有未上线的 Unit，全部完成后会进入运行反馈阶段。',
      ]
      : [
        '### ⚠️ 部署未完成（production）',
        '',
        `结果：\`${process.env.DEPLOY_RESULT || 'unknown'}\`（可能是审批被拒绝、取消或冒烟测试失败）。时间：${now}。[查看日志](${runUrl})`,
        '',
        '相关卡片已退回「构建测试」，下一次推送到 main（或手动运行 deploy 工作流）时会重新进入上线审批。',
      ];
    await aidlc.comment(n, body.join('\n'));
  }

  await core.summary
    .addHeading(ok ? 'AI-DLC 看板：已上线' : 'AI-DLC 看板：部署未完成，卡片已退回', 3)
    .addList(items.map((i) => `#${i.number} ${i.title} → ${ok ? (i.kind === 'intent' ? 'operate' : 'done') : 'test'}`))
    .write();
}

module.exports = { prepare, post };
