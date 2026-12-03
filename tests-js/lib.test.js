'use strict';
// .github/aidlc/lib.js 的本地单元测试（不访问网络）。运行：node tests-js/lib.test.js  或  node --test tests-js/
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('path');

const lib = require(path.join(__dirname, '..', '.github', 'aidlc', 'lib.js'));
const cfg = lib.loadConfig(path.join(__dirname, '..', '.github', 'aidlc', 'aidlc.config.json'));

test('parseMarkers：产物 PR 与代码 PR 标记', () => {
  const art = 'blah\nAIDLC-Intent: #12\nAIDLC-Stage: requirements\n';
  assert.deepEqual(lib.parseMarkers(art, cfg), { intent: 12, stage: 'requirements', unit: null });
  const code = 'AIDLC-Unit: #34\nCloses #34';
  assert.deepEqual(lib.parseMarkers(code, cfg), { intent: null, stage: null, unit: 34 });
  // 宽松：无空格、无 #、大小写
  assert.equal(lib.parseMarkers('aidlc-unit:#7', cfg).unit, 7);
  assert.equal(lib.parseMarkers('AIDLC-Intent: 5', cfg).intent, 5);
  // PR 模板里的占位符不应被识别
  assert.deepEqual(lib.parseMarkers('AIDLC-Intent: #\nAIDLC-Stage: \n\n<!--\nAIDLC-Unit: #\nCloses #\n-->', cfg),
    { intent: null, stage: null, unit: null });
  assert.deepEqual(lib.parseMarkers(null, cfg), { intent: null, stage: null, unit: null });
});

test('parseCommand：指令与原因', () => {
  assert.deepEqual(lib.parseCommand('/approve'), { command: '/approve', reason: '' });
  assert.deepEqual(lib.parseCommand('  /changes 请补充退款场景\n第二行'), { command: '/changes', reason: '请补充退款场景\n第二行' });
  assert.deepEqual(lib.parseCommand('/changes：缺少验收标准'), { command: '/changes', reason: '缺少验收标准' });
  assert.deepEqual(lib.parseCommand('/ACCEPT-AS-IS'), { command: '/accept-as-is', reason: '' });
  assert.deepEqual(lib.parseCommand('/done 验收通过'), { command: '/done', reason: '验收通过' });
  assert.equal(lib.parseCommand('/approved'), null);
  assert.equal(lib.parseCommand('/accept'), null);
  assert.equal(lib.parseCommand('我觉得可以 /approve'), null);
  assert.equal(lib.parseCommand(''), null);
});

test('findOption / resolveOptionName：按 name 或 value 查选项', () => {
  assert.equal(lib.resolveOptionName(cfg, 'waiting_on', 'Human'), '👤 Human');
  assert.equal(lib.resolveOptionName(cfg, 'waiting_on', 'None'), '—');
  assert.equal(lib.resolveOptionName(cfg, 'waiting_on', '❓ Answers'), '❓ Answers');
  assert.equal(lib.resolveOptionName(cfg, 'approver_role', 'architects+po'), '架构师+PO');
  assert.equal(lib.resolveOptionName(cfg, 'approver_role', 'none'), '—');
  assert.equal(lib.resolveOptionName(cfg, 'phase', 'construction'), 'Construction');
  assert.equal(lib.resolveOptionName(cfg, 'status', 'gate_go'), '👤 Go/No-Go');
  assert.equal(lib.resolveOptionName(cfg, 'gate_decision', 'Accepted as-is'), 'Accepted as-is');
  assert.throws(() => lib.resolveOptionName(cfg, 'waiting_on', 'Robot'), /没有选项/);
  assert.throws(() => lib.resolveOptionName(cfg, 'no_such_field', 'x'), /没有 key/);
});

test('status 工具函数', () => {
  assert.equal(lib.statusKeyFromName(cfg, '🧪 构建测试'), 'test');
  assert.equal(lib.statusKeyFromName(cfg, 'operate'), 'operate');
  assert.equal(lib.statusKeyFromName(cfg, '不存在'), null);
  assert.deepEqual(lib.statusSideFields(cfg, 'intake'), { phase: 'Ideation', waiting_on: 'Human', approver_role: 'business' });
  assert.deepEqual(lib.statusSideFields(cfg, 'build_ai'), { phase: 'Construction', waiting_on: 'AI', approver_role: 'none' });
  assert.ok(lib.statusIndex(cfg, 'test') < lib.statusIndex(cfg, 'gate_release'));
  assert.equal(lib.fieldName(cfg, 'status'), 'Status');
  assert.equal(lib.fieldName(cfg, 'revision'), 'Revision #');
});

test('gate 工具函数', () => {
  assert.deepEqual(lib.allowedCommands(cfg.gates.gate_go), ['/approve', '/changes', '/accept-as-is', '/reject']);
  assert.deepEqual(lib.allowedCommands(cfg.gates.gate_req), ['/approve', '/changes', '/accept-as-is']);
  assert.deepEqual(lib.allowedCommands(cfg.gates.operate), ['/done']);
  const r1 = lib.evaluateApproval(['architects', 'po'], ['aidlc:intent', 'gate:approved:po']);
  assert.deepEqual(r1, { approved: ['po'], missing: ['architects'], complete: false });
  assert.equal(lib.evaluateApproval(['architects', 'po'], ['gate:approved:po', 'gate:approved:architects']).complete, true);
});

test('pickIteration：Bolt 序号按 startDate 排序', () => {
  const its = [
    { id: 'c', title: 'Bolt 3', startDate: '2026-12-13' },
    { id: 'a', title: 'Bolt 1', startDate: '2026-12-07' },
    { id: 'b', title: 'Bolt 2', startDate: '2026-12-10' },
  ];
  assert.equal(lib.pickIteration(its, 1).iteration.id, 'a');
  assert.equal(lib.pickIteration(its, '2').iteration.id, 'b');
  assert.deepEqual(lib.pickIteration(its, 9), { iteration: its[0], clamped: true });
  assert.equal(lib.pickIteration(its, 'Bolt 2').iteration.id, 'b');
  assert.equal(lib.pickIteration([], 1).iteration, null);
});

test('表单与文本解析', () => {
  const body = '### 背景\n\n复购下降\n\n### 约束与截止日期\n\n需在 2027-3-31 前上线\n\n### 优先级\n\nP1 - 高\n\n### 关联 Intent\n\n_No response_';
  const f = lib.parseIssueForm(body);
  assert.equal(f['背景'], '复购下降');
  assert.equal(f['关联 Intent'], '');
  assert.equal(lib.extractDate(f['约束与截止日期']), '2027-03-31');
  assert.equal(lib.extractDate('2027-02-30'), null);
  assert.equal(lib.priorityToBusinessValue(f['优先级']), 8);
  assert.equal(lib.extractIssueNumber('#12'), 12);
  assert.equal(lib.extractIssueNumber('https://github.com/o/r/issues/7'), 7);
  assert.equal(lib.extractIssueNumber(' 3 '), 3);
  assert.equal(lib.extractIssueNumber('无'), null);
  assert.equal(lib.renderTemplate(cfg.conventions.artifact_branch, { number: 1, stage: 'design' }), 'aidlc/intent-1/design');
  assert.equal(lib.issueKind(['aidlc:unit'], null), 'unit');
  assert.equal(lib.issueKind([], 'Intent'), 'intent');
  assert.match(lib.formatTime('2026-12-03T08:05:09Z'), /^2026-12-03 16:05:09（北京时间）$/);
});

test('units.json 校验与 Unit 正文', () => {
  const doc = {
    units: [
      { id: 'U1', title: '积分累积', description: '消费得积分', stories: ['US1.1'], depends_on: [], bolt: 1, complexity: 'M', definition_of_done: ['单测通过'] },
      { id: 'U2', title: '积分兑换', depends_on: ['U1'], bolt: 2 },
    ],
    bolts: [{ bolt: 1, units: ['U1'], goal: '跑通积分累积' }],
  };
  assert.deepEqual(lib.validateUnitsDoc(doc), []);
  assert.ok(lib.validateUnitsDoc({ units: [{ id: 'U1', title: 'x', depends_on: ['U9'] }] })[0].includes('U9'));
  assert.ok(lib.validateUnitsDoc({}).length > 0);
  const b1 = lib.renderUnitBody(doc.units[0], 5, doc.bolts, {}, cfg);
  assert.match(b1, /AIDLC-Intent: #5/);
  assert.match(b1, /跑通积分累积/);
  assert.match(b1, /- \[ \] 单测通过/);
  const b2 = lib.renderUnitBody(doc.units[1], 5, doc.bolts, { U1: 11 }, cfg);
  assert.match(b2, /U1（#11）/);
});

test('setStatus：用模拟 GraphQL 验证选项 ID 解析', async () => {
  const calls = [];
  const fields = [
    { name: 'Status', dataType: 'SINGLE_SELECT', options: cfg.statuses.map((s) => s.name) },
    ...cfg.fields.filter((f) => f.type === 'SINGLE_SELECT').map((f) => ({ name: f.name, dataType: 'SINGLE_SELECT', options: f.options.map((o) => o.name) })),
    { name: 'Revision #', dataType: 'NUMBER' },
    { name: 'Bolt', dataType: 'ITERATION', iterations: [{ id: 'it2', title: 'Bolt 2', startDate: '2026-12-10' }, { id: 'it1', title: 'Bolt 1', startDate: '2026-12-07' }] },
  ].map((f, i) => ({
    __typename: 'X', id: `F${i}`, name: f.name, dataType: f.dataType,
    options: f.options && f.options.map((n) => ({ id: `opt:${n}`, name: n })),
    configuration: f.iterations && { iterations: f.iterations, completedIterations: [] },
  }));
  const github = {
    graphql: async (q, vars) => {
      calls.push({ q, vars });
      if (q.includes('organization(login')) return { organization: { projectV2: { id: 'P1', title: 'T', url: 'u', number: 1, fields: { nodes: fields } } } };
      if (q.includes('updateProjectV2ItemFieldValue')) return { updateProjectV2ItemFieldValue: { projectV2Item: { id: vars.i } } };
      throw new Error('unexpected query');
    },
  };
  const context = { repo: { owner: 'o', repo: 'r' } };
  const core = { info() {}, warning() {} };
  process.env.AIDLC_PROJECT_OWNER = 'o';
  process.env.AIDLC_PROJECT_NUMBER = '1';
  const c = lib.create({ github, context, core, config: cfg });
  await c.setStatus('ITEM', 'gate_design');
  const updates = calls.filter((x) => x.q.includes('updateProjectV2ItemFieldValue')).map((x) => x.vars.v.singleSelectOptionId);
  assert.deepEqual(updates, ['opt:👤 设计&Bolt评审', 'opt:Inception', 'opt:👤 Human', 'opt:架构师+PO']);
  await c.setField('ITEM', 'bolt', 1);
  assert.deepEqual(calls[calls.length - 1].vars.v, { iterationId: 'it1' });
  await c.setField('ITEM', 'revision', 2);
  assert.deepEqual(calls[calls.length - 1].vars.v, { number: 2 });
  // Project 只查询一次（缓存）
  assert.equal(calls.filter((x) => x.q.includes('organization(login')).length, 1);
});
