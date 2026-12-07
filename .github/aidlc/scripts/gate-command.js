'use strict';
/**
 * gate-command.yml 的处理逻辑：Intent issue 上的 /approve /changes /reject /accept-as-is /done。
 *
 * 规则（见 sample 仓库 docs/contract.md「gate-command.yml 规则」）：
 *   1. 读取 Intent 当前 Status → config.gates[status]；不是 Gate → 回复提示。
 *   2. 评论人必须属于 gate.required_teams 中至少一个 team（active 成员）。
 *   3. /approve：按评论人所属 team 打 gate:approved:<team> 标签；全部 required team 齐了才通过：
 *        合并产物 PR（squash）→（设计评审）按 units.json 建 Unit sub-issues → Intent 流转到 on_approve。
 *   4. /changes <原因>：回到 on_changes（AI 重做），Revision+1。
 *   5. /accept-as-is：Revision ≥ accept_as_is_after_revisions 时等同 approve（Gate Decision=Accepted as-is）。
 *   6. /reject：仅 allow_reject 的 Gate；Status=done，关闭 PR 与 issue（not planned）。
 *   7. /done：运行反馈阶段（operate）结束，关闭 Intent。
 */
const lib = require('../lib.js');

module.exports = async ({ github, context, core }) => {
  const aidlc = lib.create({ github, context, core });
  const cfg = aidlc.config;
  const { owner, repo } = context.repo;
  const issue = context.payload.issue;
  const commentObj = context.payload.comment;
  const actor = commentObj.user.login;
  const N = issue.number;

  const cmd = aidlc.parseCommand(commentObj.body);
  if (!cmd) {
    core.info('评论不是 AIDLC 指令，忽略');
    return;
  }
  core.info(`收到指令 ${cmd.command}（来自 @${actor}）`);
  try {
    await github.rest.reactions.createForIssueComment({ owner, repo, comment_id: commentObj.id, content: 'eyes' });
  } catch (e) { /* 表情回应失败不影响流程 */ }

  const reply = (body) => aidlc.comment(N, body);
  const statusName = (k) => aidlc.statusDef(k).name;
  const teamLabel = (t) => `${cfg.teams[t].role_label}（@${owner}/${cfg.teams[t].slug}）`;

  // ---- 1. 当前状态与 Gate -------------------------------------------------
  const itemId = await aidlc.findOrAddItem(issue.node_id);
  const values = await aidlc.getItemValues(itemId);
  const statusKey = aidlc.valueOf(values, 'status');
  const gate = statusKey ? cfg.gates[statusKey] : null;
  if (!gate) {
    await reply(`ℹ️ @${actor} 当前状态为「${statusKey ? statusName(statusKey) : '未设置'}」，不是审批节点，指令 \`${cmd.command}\` 未执行。\n\n`
      + `审批节点：${Object.keys(cfg.gates).map(statusName).join('、')}。`);
    return;
  }
  const allowed = aidlc.allowedCommands(gate);
  if (!allowed.includes(cmd.command)) {
    await reply(`ℹ️ @${actor} 当前节点「${statusName(statusKey)}」可用的指令：${allowed.map((c) => `\`${c}\``).join(' ')}。`);
    return;
  }

  // ---- 2. 审批人 team 校验 ------------------------------------------------
  const memberTeams = [];
  for (const t of gate.required_teams) {
    if (await aidlc.isTeamMember(owner, t, actor)) memberTeams.push(t);
  }
  if (!memberTeams.length) {
    await reply(`⛔ @${actor} 您不在本节点「${statusName(statusKey)}」的审批团队中，指令 \`${cmd.command}\` 未执行。\n\n`
      + `需要以下团队之一的成员操作：${gate.required_teams.map(teamLabel).join('、')}。`);
    return;
  }
  const roles = memberTeams.map((t) => cfg.teams[t].role_label).join(' + ');
  const now = aidlc.formatTime();
  const revision = Number(aidlc.valueOf(values, 'revision') || 0);
  const artifactBranch = gate.artifact_stage
    ? aidlc.renderTemplate(cfg.conventions.artifact_branch, { number: N, stage: gate.artifact_stage })
    : null;

  async function findArtifactPr() {
    if (!artifactBranch) return null;
    const r = await github.rest.pulls.list({ owner, repo, state: 'open', head: `${owner}:${artifactBranch}`, per_page: 10 });
    if (r.data[0]) return r.data[0];
    // 兜底：Copilot 等 AI 无法控制分支名时（如 copilot/xxx），按 PR body 里的 AIDLC-Intent / AIDLC-Stage 标记查找
    const all = await github.paginate(github.rest.pulls.list, { owner, repo, state: 'open', per_page: 100 });
    return all.find((p) => {
      const m = aidlc.parseMarkers(p.body || '', cfg);
      return m.intent === N && m.stage === gate.artifact_stage;
    }) || null;
  }

  // 下一步提示
  function nextStepHint(newStatus, units) {
    const stage = Object.entries(cfg.stages).find(([, s]) => s.ai_status === newStatus);
    if (newStatus === 'build_ai' && units && units.length) {
      return ['**下一步**：开发者在 IDE 中对 AI 说「为 Unit #<编号> 生成代码」（`aidlc-board` skill），依次处理以下 Unit：', ...units.map((u) => `- #${u.number}　${u.title}`)].join('\n');
    }
    if (stage) return `**下一步**：开发者在 IDE 中对 AI 说「跑 Intent #${N} 的下一阶段」（\`aidlc-board\` skill；也可直接运行 \`python3 tools/aidlc.py run ${N}\`），AI 将生成「${stage[0]}」阶段产物（${stage[1].aidlc_stages}）。`;
    if (newStatus === 'done') return '**流程结束** ✅';
    return '';
  }

  // ---- 把 issue 评论里的答案（`Q2: B`）回填到产物 PR 的 questions.md ----------------
  // 人习惯在 issue 下直接回答；Gate 通过前写回 `[Answer]:`，保证合并进 main 的产物是"已回答"状态，
  // 下游阶段的 AI 读到的就是最终答案（AI-DLC：问题文件是事实来源）。
  let remainingUnanswered = null; // null = 未检查
  async function backfillAnswers(pr) {
    const qPath = `${aidlc.renderTemplate(cfg.conventions.intent_dir, { number: N })}/${cfg.stages[gate.artifact_stage].dir}/questions.md`;
    const comments = await github.paginate(github.rest.issues.listComments, { owner, repo, issue_number: N, per_page: 100 });
    const answers = new Map();
    for (const c of comments) {
      if (!c.user || c.user.type === 'Bot') continue;
      for (const m of (c.body || '').matchAll(/^\s*Q(\d+)\s*[:：]\s*(.+)$/gm)) answers.set(Number(m[1]), `${m[2].trim()}（来自 issue 评论 @${c.user.login}）`);
    }
    let file;
    try {
      file = await github.rest.repos.getContent({ owner, repo, path: qPath, ref: pr.head.ref });
    } catch (e) { core.info(`未找到 ${qPath}，跳过答案回填`); return 0; }
    const text = Buffer.from(file.data.content, 'base64').toString('utf8');
    let filled = 0;
    // 按 "## Qn." 切段，只填空的 [Answer]:
    const out = text.split(/(?=^##\s*Q\d+\.)/m).map((sec) => {
      const h = sec.match(/^##\s*Q(\d+)\./);
      if (!h || !answers.has(Number(h[1]))) return sec;
      return sec.replace(/^\[Answer\]:[ \t]*$/m, () => { filled++; return `[Answer]: ${answers.get(Number(h[1]))}`; });
    }).join('');
    remainingUnanswered = (out.match(/^\[Answer\]:[ \t]*$/gm) || []).length;
    if (!filled) return 0;
    await github.rest.repos.createOrUpdateFileContents({
      owner, repo, path: qPath, branch: pr.head.ref, sha: file.data.sha,
      message: `aidlc(intent-${N}): 回填 issue 评论中的 ${filled} 个答案到 questions.md`,
      content: Buffer.from(out, 'utf8').toString('base64'),
    });
    return filled;
  }

  async function mergeWithRetry(pr, params) {
    for (let i = 0; i < 5; i++) {
      try { return await github.rest.pulls.merge(params); } catch (e) {
        // 刚回填完答案时 PR 可合并性还在重新计算（405/409），稍等重试
        if (i < 4 && [405, 409].includes(e.status)) { await new Promise((r) => setTimeout(r, 4000)); continue; }
        throw e;
      }
    }
  }

  // ---- 通过 Gate ----------------------------------------------------------
  async function passGate(decision) {
    const decisionName = decision; // Gate Decision 选项名：Approved / Accepted as-is
    let mergedPr = null;
    let unitsDoc = null;

    if (gate.artifact_stage) {
      const pr = await findArtifactPr();
      if (!pr) {
        await reply(`❌ 未找到产物 PR（head 分支 \`${artifactBranch}\`，状态 open），无法通过 Gate。\n\n`
          + `请开发者先在 IDE 中对 AI 说「跑 Intent #${N} 的下一阶段」（\`aidlc-board\` skill）生成产物 PR，再重新 \`${cmd.command}\`。`);
        return;
      }
      // 设计评审：合并前先校验 units.json，避免合并后才发现格式错误
      if (gate.create_units) {
        const unitsPath = `${aidlc.renderTemplate(cfg.conventions.intent_dir, { number: N })}/${cfg.stages[gate.artifact_stage].dir}/units.json`;
        try {
          const f = await github.rest.repos.getContent({ owner, repo, path: unitsPath, ref: pr.head.sha });
          unitsDoc = JSON.parse(Buffer.from(f.data.content, 'base64').toString('utf8'));
        } catch (e) {
          await reply(`❌ 读取/解析 \`${unitsPath}\` 失败（PR #${pr.number}）：${e.message}\n\n请修正后重新 \`${cmd.command}\`。`);
          return;
        }
        const errors = aidlc.validateUnitsDoc(unitsDoc);
        if (errors.length) {
          await reply(`❌ \`${unitsPath}\` 校验未通过：\n${errors.map((x) => `- ${x}`).join('\n')}\n\n可以 \`/changes <意见>\` 让 AI 修正。`);
          return;
        }
      }
      const filled = await backfillAnswers(pr);
      if (filled) core.info(`已回填 ${filled} 个答案到 questions.md`);
      try {
        await mergeWithRetry(pr, {
          owner, repo, pull_number: pr.number, merge_method: 'squash',
          commit_title: `${pr.title} (#${pr.number})`,
          commit_message: `Gate「${statusName(statusKey)}」${decisionName} by @${actor}（${roles}）`,
        });
        mergedPr = pr;
      } catch (e) {
        await reply(`❌ 合并产物 PR #${pr.number} 失败：${e.message}\n\n`
          + '常见原因：CI 未通过、分支保护要求的 Review 未满足（GitHub App 需在 ruleset 中设为可绕过）、存在冲突。处理后请重新发送指令。');
        core.setFailed(`merge failed: ${e.message}`);
        return;
      }
    }

    // 设计评审通过：创建 Unit sub-issues
    let units = [];
    if (gate.create_units && unitsDoc) units = await createUnits(unitsDoc);

    // Intent 流转
    await aidlc.setStatus(itemId, gate.on_approve);
    await aidlc.setField(itemId, 'gate_decision', decisionName);
    await aidlc.setField(itemId, 'revision', 0);
    await aidlc.clearGateLabels(N);

    if (remainingUnanswered === 0) {
      // 本阶段问题已全部回答：去掉 needs-answers
      await github.rest.issues.removeLabel({ owner, repo, issue_number: N, name: 'needs-answers' }).catch(() => {});
    }
    const labelsNow = await aidlc.listLabelNames(N);
    const rows = [
      `### ✅ Gate 通过：${statusName(statusKey)}`,
      '',
      '| 项目 | 内容 |',
      '|---|---|',
      `| 审批人 | @${actor}（${roles}） |`,
      `| 审批团队 | ${gate.required_teams.map((t) => cfg.teams[t].role_label).join(' + ')} 均已批准 |`,
      `| 决定 | ${decisionName} |`,
      `| 时间 | ${now} |`,
      `| 合并的产物 PR | ${mergedPr ? `#${mergedPr.number}` : '—'} |`,
      `| 修订轮次 | ${revision} |`,
      `| 新状态 | ${statusName(gate.on_approve)} |`,
      units.length ? `| 新建 Unit | ${units.map((u) => `#${u.number}`).join(' ')} |` : null,
      '',
      labelsNow.includes('needs-answers') ? '⚠️ 注意：本 Intent 仍带有 `needs-answers` 标签（AI 提出的澄清问题可能未全部回答）。\n' : null,
      nextStepHint(gate.on_approve, units),
    ];
    await reply(rows.filter((x) => x !== null).join('\n'));
  }

  // ---- 按 units.json 建 Unit issue ----------------------------------------
  async function createUnits(doc) {
    const existing = await aidlc.listSubIssues(N);
    const byId = {};
    for (const s of existing) {
      const m = s.title.match(/^\[([^\]]+)\]/);
      if (m) byId[m[1]] = s;
    }
    const agent = process.env.AIDLC_AI_AGENT;
    const created = [];
    const results = [];
    for (const u of doc.units) {
      let issueObj = byId[u.id];
      if (issueObj) {
        core.info(`Unit ${u.id} 已存在（#${issueObj.number}），跳过创建`);
      } else {
        issueObj = await aidlc.createIssue({
          title: `[${u.id}] ${u.title}`,
          body: aidlc.renderUnitBody(u, N, doc.bolts, {}),
          labels: ['aidlc:unit'],
          type: 'Unit',
        });
        await aidlc.addSubIssue(N, issueObj.id);
        created.push(u);
        core.info(`已创建 Unit ${u.id} → #${issueObj.number}`);
      }
      byId[u.id] = issueObj;
      const unitItem = await aidlc.findOrAddItem(issueObj.node_id);
      await aidlc.setStatus(unitItem, 'build_ai');
      if (agent) await aidlc.setField(unitItem, 'ai_agent', agent);
      await aidlc.setField(unitItem, 'unit_id', u.id);
      await aidlc.setField(unitItem, 'revision', 0);
      if (u.bolt) {
        try {
          await aidlc.setField(unitItem, 'bolt', Number(u.bolt));
        } catch (e) {
          core.warning(`Unit ${u.id} 设置 Bolt 失败：${e.message}`);
        }
      }
      results.push({ number: issueObj.number, title: issueObj.title });
    }
    // 第二遍：把依赖渲染成 #issue 链接
    const depNumbers = Object.fromEntries(Object.entries(byId).map(([k, v]) => [k, v.number]));
    for (const u of created) {
      if (!(u.depends_on || []).length) continue;
      await github.rest.issues.update({ owner, repo, issue_number: byId[u.id].number, body: aidlc.renderUnitBody(u, N, doc.bolts, depNumbers) });
    }
    return results;
  }

  // ---- 分发指令 -----------------------------------------------------------
  switch (cmd.command) {
    case '/approve':
    case '/accept-as-is': {
      if (cmd.command === '/accept-as-is' && revision < cfg.accept_as_is_after_revisions) {
        await reply(`ℹ️ \`/accept-as-is\` 仅在修订 ≥ ${cfg.accept_as_is_after_revisions} 轮后可用（当前 Revision #${revision}）。请使用 \`/approve\` 或 \`/changes <意见>\`。`);
        return;
      }
      await aidlc.addLabels(N, memberTeams.map((t) => `${lib.GATE_LABEL_PREFIX}${t}`));
      const { complete, missing } = aidlc.evaluateApproval(gate.required_teams, await aidlc.listLabelNames(N));
      if (!complete) {
        await reply(`🟡 已记录 @${actor}（${roles}）的批准（${now}）。\n\n还需要以下团队批准：${missing.map(teamLabel).join('、')}。`);
        return;
      }
      await passGate(cmd.command === '/accept-as-is' ? 'Accepted as-is' : 'Approved');
      return;
    }

    case '/changes': {
      await aidlc.setStatus(itemId, gate.on_changes);
      await aidlc.setField(itemId, 'revision', revision + 1);
      await aidlc.setField(itemId, 'gate_decision', 'Changes Requested');
      await aidlc.clearGateLabels(N);
      await reply([
        `### 🔁 要求修改：${statusName(statusKey)}`,
        '',
        '| 项目 | 内容 |',
        '|---|---|',
        `| 提出人 | @${actor}（${roles}） |`,
        `| 时间 | ${now} |`,
        `| 修订轮次 | ${revision} → ${revision + 1} |`,
        `| 新状态 | ${statusName(gate.on_changes)} |`,
        '',
        `**修改意见**：${cmd.reason || '（未填写，建议用 `/changes <具体意见>` 说明）'}`,
        '',
        `**下一步**：开发者在 IDE 中对 AI 说「按修改意见修订 Intent #${N}」（\`aidlc-board\` skill；也可直接运行 \`python3 tools/aidlc.py run ${N}\`），AI 会读取上述意见修订产物并更新 PR。`,
        revision + 1 >= cfg.accept_as_is_after_revisions ? `\n> 已修订 ${revision + 1} 轮，下次评审时可使用 \`/accept-as-is\` 接受现状。` : '',
      ].join('\n'));
      return;
    }

    case '/reject': {
      const pr = await findArtifactPr();
      await aidlc.setStatus(itemId, gate.on_reject || 'done');
      await aidlc.setField(itemId, 'gate_decision', 'Rejected');
      await aidlc.clearGateLabels(N);
      await aidlc.addLabels(N, ['aidlc:rejected']);
      await reply([
        `### ⛔ 已否决：${statusName(statusKey)}`,
        '',
        '| 项目 | 内容 |',
        '|---|---|',
        `| 决定人 | @${actor}（${roles}） |`,
        `| 时间 | ${now} |`,
        `| 原因 | ${cmd.reason || '（未填写）'} |`,
        `| 关闭的产物 PR | ${pr ? `#${pr.number}` : '—'} |`,
      ].join('\n'));
      if (pr) {
        await github.rest.issues.createComment({ owner, repo, issue_number: pr.number, body: `Intent #${N} 已被 @${actor} 否决，关闭本产物 PR。\n\n${lib.BOT_MARK}` });
        await github.rest.pulls.update({ owner, repo, pull_number: pr.number, state: 'closed' });
      }
      await github.rest.issues.update({ owner, repo, issue_number: N, state: 'closed', state_reason: 'not_planned' });
      return;
    }

    case '/done': {
      await aidlc.setStatus(itemId, gate.on_approve || 'done');
      await reply([
        '### ✅ Intent 完成',
        '',
        '| 项目 | 内容 |',
        '|---|---|',
        `| 验收人 | @${actor}（${roles}） |`,
        `| 时间 | ${now} |`,
        cmd.reason ? `| 备注 | ${cmd.reason} |` : null,
        '',
        '如有新的需求或运行期反馈，请新建 Intent / Incident。',
      ].filter((x) => x !== null).join('\n'));
      await github.rest.issues.update({ owner, repo, issue_number: N, state: 'closed', state_reason: 'completed' });
      return;
    }

    default:
      core.info(`未处理的指令 ${cmd.command}`);
  }
};
