'use strict';
/**
 * AI-DLC 看板自动化公共库（供 actions/github-script@v7 通过 require 引入）。
 *
 * 分两部分：
 *   1. 纯函数（不访问网络）：解析 PR 标记、解析 /approve 等指令、按 key/value 查选项……
 *      这些函数有本地单元测试：node tests-js/lib.test.js
 *   2. create({ github, context, core }) 返回的“客户端”：用传入的 octokit（GitHub App 令牌）
 *      调 GraphQL/REST 操作 org Project（字段/选项/迭代）、issue、team 成员校验。
 *
 * 约定（见 sample 仓库 docs/contract.md）：
 *   - 字段名、选项名一律从 aidlc.config.json 读取，代码里不硬编码中文选项名。
 *   - Status 字段名固定为 "Status"；状态按 statuses[].key 引用。
 *   - waiting_on / approver_role 的选项带 value，按 value 匹配。
 *   - Bolt（迭代字段）用 1 起始的 Bolt 序号：第 n 个 Bolt = 按 startDate 排序后的第 n 个迭代。
 */

const fs = require('fs');
const path = require('path');

const STATUS_KEY = 'status';
const DEFAULT_STATUS_FIELD_NAME = 'Status';
const BOT_MARK = '<!-- aidlc-bot -->';
const GATE_LABEL_PREFIX = 'gate:approved:';
const COMMANDS = ['/approve', '/changes', '/reject', '/accept-as-is', '/done'];

// ---------------------------------------------------------------------------
// 纯函数
// ---------------------------------------------------------------------------

function loadConfig(configPath) {
  const p = configPath || process.env.AIDLC_CONFIG_PATH || path.join(__dirname, 'aidlc.config.json');
  return JSON.parse(fs.readFileSync(p, 'utf8'));
}

function escapeRegExp(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/** 把 "AIDLC-Intent: #{number}" 这类模板转成宽松的正则（空格可有可无、# 可省略、大小写不敏感）。 */
function markerRegex(template) {
  let re = '';
  for (const part of template.split(/(\{number\}|\{stage\})/)) {
    if (part === '{number}') re += '(\\d+)';
    else if (part === '{stage}') re += '([A-Za-z0-9_-]+)';
    else re += escapeRegExp(part).replace(/\s+/g, '\\s*').replace(/#/g, '#?');
  }
  // 模板来自默认分支上的 aidlc.config.json（可信），字面部分已转义；生成的正则只含 \s* / #? / (\d+) 等线性片段，
  // 没有嵌套量词，不存在 ReDoS 风险。
  return new RegExp(re, 'i'); // nosemgrep: javascript.lang.security.audit.detect-non-literal-regexp.detect-non-literal-regexp
}

/** 从 PR/issue 正文中解析 AIDLC 标记。返回 { intent, stage, unit }，未出现的为 null。 */
function parseMarkers(text, config) {
  const conv = (config && config.conventions) || {};
  const body = text || '';
  const pick = (tpl, fallback) => {
    const m = body.match(markerRegex(tpl || fallback));
    return m ? m[1] : null;
  };
  const intent = pick(conv.pr_marker_intent, 'AIDLC-Intent: #{number}');
  const stage = pick(conv.pr_marker_stage, 'AIDLC-Stage: {stage}');
  const unit = pick(conv.pr_marker_unit, 'AIDLC-Unit: #{number}');
  return {
    intent: intent ? Number(intent) : null,
    stage: stage ? stage.toLowerCase() : null,
    unit: unit ? Number(unit) : null,
  };
}

/** 解析 issue 评论里的 Gate 指令。只认评论开头的指令；返回 { command, reason } 或 null。 */
function parseCommand(body) {
  if (!body) return null;
  const text = String(body).replace(/\r\n/g, '\n').trim();
  const m = text.match(/^\/(approve|changes|reject|accept-as-is|done)(?![\w-])([\s\S]*)$/i);
  if (!m) return null;
  const reason = m[2].replace(/^[\s:：]+/, '').trim();
  return { command: '/' + m[1].toLowerCase(), reason };
}

/** 把 "aidlc/intent-{number}/{stage}" 这类模板填上变量。 */
function renderTemplate(tpl, vars) {
  return String(tpl).replace(/\{(\w+)\}/g, (all, k) => (vars && vars[k] !== undefined ? String(vars[k]) : all));
}

/** 解析 Issue 表单生成的正文（"### 标题\n\n内容"），返回 { 标题: 内容 }；"_No response_" 视为空。 */
function parseIssueForm(body) {
  const out = {};
  if (!body) return out;
  let current = null;
  let buf = [];
  const flush = () => {
    if (current !== null) {
      const v = buf.join('\n').trim();
      out[current] = v === '_No response_' ? '' : v;
    }
  };
  for (const line of String(body).replace(/\r\n/g, '\n').split('\n')) {
    const h = line.match(/^###\s+(.+?)\s*$/);
    if (h) {
      flush();
      current = h[1];
      buf = [];
    } else if (current !== null) {
      buf.push(line);
    }
  }
  flush();
  return out;
}

/** 从文本中提取第一个 YYYY-MM-DD 日期（校验合法性），没有返回 null。 */
function extractDate(text) {
  const m = String(text || '').match(/(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})/);
  if (!m) return null;
  const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])];
  const dt = new Date(Date.UTC(y, mo - 1, d));
  if (dt.getUTCFullYear() !== y || dt.getUTCMonth() !== mo - 1 || dt.getUTCDate() !== d) return null;
  return `${m[1]}-${String(mo).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
}

/** 从 "#12" / "12" / ".../issues/12" 中提取 issue 号。 */
function extractIssueNumber(text) {
  const s = String(text || '');
  const m = s.match(/\/issues\/(\d+)/) || s.match(/#(\d+)/) || s.match(/^\s*(\d+)\s*$/);
  return m ? Number(m[1]) : null;
}

/** 优先级下拉（P0..P3）→ Business Value（1-10）。 */
function priorityToBusinessValue(text) {
  const m = String(text || '').match(/P([0-3])/i);
  if (!m) return null;
  return { 0: 10, 1: 8, 2: 5, 3: 3 }[m[1]];
}

/** 在选项列表中查找：先按 name 精确匹配，再按 value 精确匹配，再忽略大小写。 */
function findOption(options, value) {
  if (value === null || value === undefined || !Array.isArray(options)) return null;
  const v = String(value);
  const lv = v.toLowerCase();
  return (
    options.find((o) => o.name === v) ||
    options.find((o) => o.value !== undefined && String(o.value) === v) ||
    options.find((o) => o.value !== undefined && String(o.value).toLowerCase() === lv) ||
    options.find((o) => String(o.name).toLowerCase() === lv) ||
    null
  );
}

function statusFieldName(config) {
  return config.status_field_name || DEFAULT_STATUS_FIELD_NAME;
}

/** Status 的“选项表”：name=看板列名，value=key。 */
function statusOptions(config) {
  return config.statuses.map((s) => ({ name: s.name, value: s.key }));
}

function statusDef(config, keyOrName) {
  const opt = findOption(statusOptions(config), keyOrName);
  return opt ? config.statuses.find((s) => s.key === opt.value) : null;
}

function statusKeyFromName(config, name) {
  const s = statusDef(config, name);
  return s ? s.key : null;
}

function statusIndex(config, key) {
  return config.statuses.findIndex((s) => s.key === key);
}

function fieldDef(config, key) {
  if (key === STATUS_KEY) {
    return { key: STATUS_KEY, name: statusFieldName(config), type: 'SINGLE_SELECT', options: statusOptions(config) };
  }
  return config.fields.find((f) => f.key === key) || null;
}

/** 某个 field key 对应的 Project 字段名（查不到则抛错，避免静默写错字段）。 */
function fieldName(config, key) {
  const f = fieldDef(config, key);
  if (!f) throw new Error(`aidlc.config.json 中没有 key=${key} 的字段`);
  return f.name;
}

/** 解析单选字段的目标选项名（输入可以是选项名或 value）。 */
function resolveOptionName(config, key, value) {
  const f = fieldDef(config, key);
  if (!f) throw new Error(`aidlc.config.json 中没有 key=${key} 的字段`);
  if (!f.options) return String(value);
  const opt = findOption(f.options, value);
  if (!opt) {
    const all = f.options.map((o) => (o.value !== undefined ? `${o.name}(${o.value})` : o.name)).join(', ');
    throw new Error(`字段「${f.name}」没有选项 "${value}"，可选：${all}`);
  }
  return opt.name;
}

/** 某个 status 行附带的字段：phase / waiting_on / approver_role（approver 为 null → "none"）。 */
function statusSideFields(config, statusKey) {
  const s = statusDef(config, statusKey);
  if (!s) throw new Error(`未知的 status key: ${statusKey}`);
  return { phase: s.phase, waiting_on: s.waiting_on, approver_role: s.approver || 'none' };
}

function sortIterations(iterations) {
  return [...(iterations || [])].sort((a, b) => String(a.startDate).localeCompare(String(b.startDate)));
}

/**
 * 选迭代：数字 n = 第 n 个 Bolt（1 起始，按 startDate 排序；超出范围取最后一个）；
 * 字符串 = 迭代标题或 id。返回 { iteration, clamped }。
 */
function pickIteration(iterations, value) {
  const list = sortIterations(iterations);
  if (!list.length) return { iteration: null, clamped: false };
  if (typeof value === 'number' || /^\d+$/.test(String(value))) {
    const n = Math.max(1, Number(value));
    const idx = Math.min(n, list.length) - 1;
    return { iteration: list[idx], clamped: n > list.length };
  }
  const v = String(value);
  return { iteration: list.find((i) => i.title === v || i.id === v) || null, clamped: false };
}

/** Gate 允许的指令。 */
function allowedCommands(gate) {
  if (!gate) return [];
  if (gate.command) return [gate.command];
  const cmds = ['/approve', '/changes', '/accept-as-is'];
  if (gate.allow_reject) cmds.push('/reject');
  return cmds;
}

/** 根据现有标签判断多团队 Gate 是否已全部批准。 */
function evaluateApproval(requiredTeams, labelNames) {
  const set = new Set(labelNames || []);
  const approved = requiredTeams.filter((t) => set.has(GATE_LABEL_PREFIX + t));
  const missing = requiredTeams.filter((t) => !set.has(GATE_LABEL_PREFIX + t));
  return { approved, missing, complete: missing.length === 0 };
}

/** 判断 issue 的种类（按标签/Issue Type）。 */
function issueKind(labelNames, typeName) {
  const set = new Set(labelNames || []);
  if (set.has('aidlc:intent') || typeName === 'Intent') return 'intent';
  if (set.has('aidlc:unit') || typeName === 'Unit') return 'unit';
  if (set.has('aidlc:incident') || typeName === 'Incident') return 'incident';
  return 'other';
}

function labelNamesOf(issue) {
  return ((issue && issue.labels) || []).map((l) => (typeof l === 'string' ? l : l.name));
}

/** 北京时间格式化：2026-12-03 16:05:09（北京时间）。 */
function formatTime(date) {
  const d = date ? new Date(date) : new Date();
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
  }).formatToParts(d).reduce((acc, p) => ({ ...acc, [p.type]: p.value }), {});
  const hour = parts.hour === '24' ? '00' : parts.hour;
  return `${parts.year}-${parts.month}-${parts.day} ${hour}:${parts.minute}:${parts.second}（北京时间）`;
}

/** 根据 units.json 中的一个 unit 生成 Unit issue 正文。depIssues: { U1: 12 } 用于把依赖渲染成 #链接。 */
function renderUnitBody(unit, intentNumber, bolts, depIssues, config) {
  const conv = (config && config.conventions) || {};
  const bolt = (bolts || []).find((b) => b.bolt === unit.bolt);
  const deps = (unit.depends_on || []).map((d) => (depIssues && depIssues[d] ? `${d}（#${depIssues[d]}）` : d));
  const lines = [
    '> 本 Unit 由 AI-DLC「设计&Bolt评审」通过后，根据 `units.json` 自动创建。',
    '',
    `**所属 Intent**：#${intentNumber}`,
    `**Unit ID**：${unit.id}　**Bolt**：${unit.bolt ?? '-'}　**复杂度**：${unit.complexity || '-'}`,
    bolt && bolt.goal ? `**Bolt 目标**：${bolt.goal}` : null,
    '',
    '### 描述',
    unit.description || '（无）',
    '',
    '### 关联用户故事',
    (unit.stories || []).length ? unit.stories.map((s) => `- ${s}`).join('\n') : '- （无）',
    '',
    '### 依赖',
    deps.length ? deps.map((d) => `- ${d}`).join('\n') : '- 无',
    '',
    '### 完成定义（DoD）',
    (unit.definition_of_done || []).length ? unit.definition_of_done.map((d) => `- [ ] ${d}`).join('\n') : '- [ ] （待补充）',
    '',
    renderTemplate(conv.pr_marker_intent || 'AIDLC-Intent: #{number}', { number: intentNumber }),
  ];
  return lines.filter((l) => l !== null).join('\n');
}

/** 校验 units.json 结构，返回错误列表（空数组表示通过）。 */
function validateUnitsDoc(doc) {
  const errors = [];
  if (!doc || !Array.isArray(doc.units) || !doc.units.length) {
    errors.push('units.json 缺少非空的 "units" 数组');
    return errors;
  }
  const ids = new Set();
  doc.units.forEach((u, i) => {
    if (!u.id) errors.push(`units[${i}] 缺少 id`);
    if (!u.title) errors.push(`units[${i}] 缺少 title`);
    if (u.id && ids.has(u.id)) errors.push(`units[${i}] id 重复：${u.id}`);
    ids.add(u.id);
  });
  doc.units.forEach((u) => (u.depends_on || []).forEach((d) => {
    if (!ids.has(d)) errors.push(`${u.id} 依赖了不存在的 Unit：${d}`);
  }));
  return errors;
}

// ---------------------------------------------------------------------------
// GitHub 客户端（需要 octokit）
// ---------------------------------------------------------------------------

function create({ github, context, core, config } = {}) {
  if (!github) throw new Error('create() 需要传入 github（octokit）');
  const cfg = config || loadConfig();
  const log = core ? (m) => core.info(m) : (m) => console.log(m);
  const warn = core ? (m) => core.warning(m) : (m) => console.warn(m);
  const repo = context ? context.repo : { owner: process.env.GITHUB_REPOSITORY_OWNER, repo: '' };
  const projectCache = new Map();

  // ---- Project ----------------------------------------------------------

  const PROJECT_FRAGMENT = `
    id title url number
    fields(first: 50) { nodes {
      __typename
      ... on ProjectV2FieldCommon { id name dataType }
      ... on ProjectV2SingleSelectField { options { id name } }
      ... on ProjectV2IterationField { configuration {
        iterations { id title startDate duration }
        completedIterations { id title startDate duration } } }
    } }`;

  function normalizeProject(p) {
    const fields = {};
    for (const f of p.fields.nodes) {
      if (!f || !f.name) continue;
      const entry = { id: f.id, name: f.name, dataType: f.dataType };
      if (f.options) entry.options = Object.fromEntries(f.options.map((o) => [o.name, o.id]));
      if (f.configuration) {
        entry.iterations = sortIterations([
          ...(f.configuration.completedIterations || []),
          ...(f.configuration.iterations || []),
        ]);
      }
      fields[f.name] = entry;
    }
    return { id: p.id, title: p.title, url: p.url, number: p.number, fields };
  }

  /** 读取 Project（org 优先，失败再按 user）及其字段/选项/迭代，结果缓存。 */
  async function getProject(owner, number) {
    const o = owner || process.env.AIDLC_PROJECT_OWNER || repo.owner;
    const n = Number(number || process.env.AIDLC_PROJECT_NUMBER);
    if (!o || !n) throw new Error('缺少 Project 配置：请设置 repo variables AIDLC_PROJECT_OWNER / AIDLC_PROJECT_NUMBER');
    const cacheKey = `${o}/${n}`;
    if (projectCache.has(cacheKey)) return projectCache.get(cacheKey);
    let p = null;
    try {
      const r = await github.graphql(
        `query($owner:String!,$number:Int!){ organization(login:$owner){ projectV2(number:$number){ ${PROJECT_FRAGMENT} } } }`,
        { owner: o, number: n });
      p = r.organization && r.organization.projectV2;
    } catch (e) {
      log(`按 organization 读取 Project 失败（${e.message}），尝试按 user 读取`);
      const r = await github.graphql(
        `query($owner:String!,$number:Int!){ user(login:$owner){ projectV2(number:$number){ ${PROJECT_FRAGMENT} } } }`,
        { owner: o, number: n });
      p = r.user && r.user.projectV2;
    }
    if (!p) throw new Error(`找不到 Project ${o}#${n}（检查 GitHub App 是否有 org Projects 读写权限）`);
    const proj = normalizeProject(p);
    projectCache.set(cacheKey, proj);
    return proj;
  }

  function projectField(project, key) {
    const name = fieldName(cfg, key);
    const f = project.fields[name];
    if (!f) throw new Error(`Project「${project.title}」中没有字段「${name}」（key=${key}），请先运行 bootstrap`);
    return f;
  }

  /** 把 issue/PR（node id）加入 Project，返回 item id。addProjectV2ItemById 本身是幂等的。 */
  async function findOrAddItem(contentNodeId) {
    const project = await getProject();
    const r = await github.graphql(
      `mutation($p:ID!,$c:ID!){ addProjectV2ItemById(input:{projectId:$p, contentId:$c}){ item { id } } }`,
      { p: project.id, c: contentNodeId });
    return r.addProjectV2ItemById.item.id;
  }

  /** 只查找、不添加：返回该 issue 在本 Project 中的 item id 或 null。 */
  async function findItem(contentNodeId) {
    const project = await getProject();
    const r = await github.graphql(
      `query($id:ID!){ node(id:$id){
         ... on Issue { projectItems(first:50){ nodes { id project { id } } } }
         ... on PullRequest { projectItems(first:50){ nodes { id project { id } } } } } }`,
      { id: contentNodeId });
    const nodes = (r.node && r.node.projectItems && r.node.projectItems.nodes) || [];
    const hit = nodes.find((x) => x.project && x.project.id === project.id);
    return hit ? hit.id : null;
  }

  /** 读取 item 的所有字段值，返回 { 字段名: 值 }（单选=选项名，数字/文本/日期=原值，迭代=标题）。 */
  async function getItemValues(itemId) {
    const FN = 'field { ... on ProjectV2FieldCommon { name } }';
    const r = await github.graphql(
      `query($id:ID!){ node(id:$id){ ... on ProjectV2Item { id fieldValues(first:50){ nodes {
         __typename
         ... on ProjectV2ItemFieldSingleSelectValue { name ${FN} }
         ... on ProjectV2ItemFieldNumberValue { number ${FN} }
         ... on ProjectV2ItemFieldTextValue { text ${FN} }
         ... on ProjectV2ItemFieldDateValue { date ${FN} }
         ... on ProjectV2ItemFieldIterationValue { title startDate ${FN} }
       } } } } }`,
      { id: itemId });
    const out = {};
    const nodes = (r.node && r.node.fieldValues && r.node.fieldValues.nodes) || [];
    for (const v of nodes) {
      if (!v || !v.field || !v.field.name) continue;
      if ('name' in v) out[v.field.name] = v.name;
      else if ('number' in v) out[v.field.name] = v.number;
      else if ('text' in v) out[v.field.name] = v.text;
      else if ('date' in v) out[v.field.name] = v.date;
      else if ('title' in v) out[v.field.name] = v.title;
    }
    return out;
  }

  /** 从 getItemValues 的结果里按 key 取值；status 返回 status key。 */
  function valueOf(values, key) {
    const raw = values[fieldName(cfg, key)];
    if (key === STATUS_KEY) return raw ? statusKeyFromName(cfg, raw) : null;
    return raw === undefined ? null : raw;
  }

  async function getStatusKey(itemId) {
    return valueOf(await getItemValues(itemId), STATUS_KEY);
  }

  /**
   * 按 key 设置字段。value：
   *   单选 → 选项名或 value（status 可用 status key）；数字 → number；文本 → string；
   *   日期 → 'YYYY-MM-DD'；迭代 → Bolt 序号（1 起始）或迭代标题。null/'' → 清空字段。
   */
  async function setField(itemId, key, value) {
    const project = await getProject();
    const pf = projectField(project, key);
    if (value === null || value === undefined || value === '') {
      await github.graphql(
        `mutation($p:ID!,$i:ID!,$f:ID!){ clearProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f}){ projectV2Item { id } } }`,
        { p: project.id, i: itemId, f: pf.id });
      log(`  ${pf.name} ← (清空)`);
      return;
    }
    let v;
    let shown = value;
    switch (pf.dataType) {
      case 'SINGLE_SELECT': {
        const name = resolveOptionName(cfg, key, value);
        const optId = pf.options && pf.options[name];
        if (!optId) throw new Error(`Project 字段「${pf.name}」缺少选项「${name}」，请运行 bootstrap 同步选项`);
        v = { singleSelectOptionId: optId };
        shown = name;
        break;
      }
      case 'NUMBER': v = { number: Number(value) }; break;
      case 'TEXT': v = { text: String(value) }; break;
      case 'DATE': v = { date: String(value) }; break;
      case 'ITERATION': {
        const { iteration, clamped } = pickIteration(pf.iterations, value);
        if (!iteration) throw new Error(`字段「${pf.name}」找不到迭代 "${value}"`);
        if (clamped) warn(`Bolt ${value} 超出已有迭代数量（${pf.iterations.length}），使用最后一个：${iteration.title}`);
        v = { iterationId: iteration.id };
        shown = iteration.title;
        break;
      }
      default:
        throw new Error(`不支持的字段类型 ${pf.dataType}（字段「${pf.name}」）`);
    }
    await github.graphql(
      `mutation($p:ID!,$i:ID!,$f:ID!,$v:ProjectV2FieldValue!){ updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,value:$v}){ projectV2Item { id } } }`,
      { p: project.id, i: itemId, f: pf.id, v });
    log(`  ${pf.name} ← ${shown}`);
  }

  /** 依次设置多个字段：{ key: value }。 */
  async function setFields(itemId, obj) {
    for (const [k, v] of Object.entries(obj)) await setField(itemId, k, v);
  }

  /** 设置 Status，并同时按 status 行设置 phase / waiting_on / approver_role（overrides 可覆盖）。 */
  async function setStatus(itemId, statusKey, overrides = {}) {
    const def = statusDef(cfg, statusKey);
    if (!def) throw new Error(`未知的 status key: ${statusKey}`);
    log(`设置看板状态 → ${def.name}`);
    await setFields(itemId, { [STATUS_KEY]: def.key, ...statusSideFields(cfg, def.key), ...overrides });
  }

  /** 只向前推进：当前状态已在目标之后（或相同）时不改，返回是否改动。用于防止并发事件把卡片“拉回去”。 */
  async function advanceStatus(itemId, statusKey, overrides = {}) {
    const current = await getStatusKey(itemId);
    if (current && statusIndex(cfg, current) >= statusIndex(cfg, statusKey)) {
      log(`当前状态 ${current} 已不早于 ${statusKey}，跳过`);
      return false;
    }
    await setStatus(itemId, statusKey, overrides);
    return true;
  }

  /** 列出本仓库内 Status=statusKey 的 Project items。 */
  async function listItemsByStatus(statusKey) {
    const project = await getProject();
    const def = statusDef(cfg, statusKey);
    const repoFull = `${repo.owner}/${repo.repo}`.toLowerCase();
    const out = [];
    let after = null;
    for (;;) {
      const r = await github.graphql(
        `query($id:ID!,$after:String,$sf:String!){ node(id:$id){ ... on ProjectV2 { items(first:100, after:$after){
           pageInfo { hasNextPage endCursor }
           nodes { id isArchived
             fieldValueByName(name:$sf){ ... on ProjectV2ItemFieldSingleSelectValue { name } }
             content { __typename ... on Issue { id databaseId number title url state
               repository { nameWithOwner } issueType { name } labels(first:30){ nodes { name } } } } } } } } }`,
        { id: project.id, after, sf: statusFieldName(cfg) });
      const conn = r.node.items;
      for (const it of conn.nodes) {
        const c = it.content;
        if (it.isArchived || !c || c.__typename !== 'Issue') continue;
        if (!it.fieldValueByName || it.fieldValueByName.name !== def.name) continue;
        if (c.repository.nameWithOwner.toLowerCase() !== repoFull) continue;
        const labels = c.labels.nodes.map((l) => l.name);
        out.push({
          itemId: it.id, nodeId: c.id, id: c.databaseId, number: c.number, title: c.title, url: c.url,
          state: c.state, labels, kind: issueKind(labels, c.issueType && c.issueType.name),
        });
      }
      if (!conn.pageInfo.hasNextPage) break;
      after = conn.pageInfo.endCursor;
    }
    return out;
  }

  // ---- Teams / issues / labels -------------------------------------------

  /** 用户是否是 config.teams[teamKey] 对应 team 的 active 成员。 */
  async function isTeamMember(org, teamKey, username) {
    const team = cfg.teams[teamKey];
    if (!team) throw new Error(`config.teams 中没有 ${teamKey}`);
    try {
      const r = await github.rest.teams.getMembershipForUserInOrg({ org, team_slug: team.slug, username });
      return r.data.state === 'active';
    } catch (e) {
      if (e.status === 404) return false;
      throw new Error(`查询 team ${team.slug} 成员失败（GitHub App 需要 org Members 读权限）：${e.message}`);
    }
  }

  async function comment(issueNumber, body) {
    const r = await github.rest.issues.createComment({ ...repo, issue_number: issueNumber, body: `${body}\n\n${BOT_MARK}` });
    return r.data;
  }

  async function getIssue(number) {
    return (await github.rest.issues.get({ ...repo, issue_number: number })).data;
  }

  async function listLabelNames(number) {
    const r = await github.rest.issues.listLabelsOnIssue({ ...repo, issue_number: number, per_page: 100 });
    return r.data.map((l) => l.name);
  }

  async function addLabels(number, labels) {
    if (!labels.length) return;
    await github.rest.issues.addLabels({ ...repo, issue_number: number, labels });
  }

  async function removeLabel(number, name) {
    try {
      await github.rest.issues.removeLabel({ ...repo, issue_number: number, name });
    } catch (e) {
      if (e.status !== 404) throw e;
    }
  }

  async function clearGateLabels(number) {
    for (const l of await listLabelNames(number)) if (l.startsWith(GATE_LABEL_PREFIX)) await removeLabel(number, l);
  }

  /** 父 issue（sub-issue 关系），没有返回 null。 */
  async function getParentIssue(number) {
    try {
      return (await github.request('GET /repos/{owner}/{repo}/issues/{issue_number}/parent', { ...repo, issue_number: number })).data;
    } catch (e) {
      if (e.status === 404) return null;
      throw e;
    }
  }

  async function listSubIssues(number) {
    return github.paginate('GET /repos/{owner}/{repo}/issues/{issue_number}/sub_issues', { ...repo, issue_number: number, per_page: 100 });
  }

  /** 挂 sub-issue。注意 REST 用的是子 issue 的数字 id（不是 number）。 */
  async function addSubIssue(parentNumber, childId) {
    await github.request('POST /repos/{owner}/{repo}/issues/{issue_number}/sub_issues', { ...repo, issue_number: parentNumber, sub_issue_id: childId });
  }

  /** 创建 issue，带 Issue Type；如果 org 未启用该类型（422 等），自动去掉 type 重试。 */
  const unavailableTypes = new Set();
  async function createIssue({ title, body, labels, type }) {
    const params = { ...repo, title, body, labels };
    if (type && !unavailableTypes.has(type)) {
      try {
        return (await github.request('POST /repos/{owner}/{repo}/issues', { ...params, type })).data;
      } catch (e) {
        if (![400, 404, 422].includes(e.status)) throw e;
        unavailableTypes.add(type);
        warn(`Issue Type「${type}」不可用（${e.message}），改为不带类型创建（标签仍会加上）`);
      }
    }
    return (await github.request('POST /repos/{owner}/{repo}/issues', params)).data;
  }

  /** 某个 Unit 是否有已合并的代码 PR（head 分支 aidlc/unit-<M>）。 */
  async function hasMergedCodePr(unitNumber) {
    const branch = renderTemplate(cfg.conventions.code_branch, { number: unitNumber });
    const r = await github.rest.pulls.list({ ...repo, state: 'closed', head: `${repo.owner}:${branch}`, per_page: 50 });
    return r.data.some((p) => p.merged_at);
  }

  /**
   * 代码 PR 合并后的看板处理（code-pr.yml 与 deploy.yml 都会调用，幂等且只向前推进）：
   *   Unit → test；若父 Intent 的全部 Unit 都已关闭/已合并 → Intent → test。
   */
  async function handleUnitMerged(unitNumber) {
    const unit = await getIssue(unitNumber);
    const unitItem = await findOrAddItem(unit.node_id);
    const unitMoved = await advanceStatus(unitItem, 'test');
    const parent = await getParentIssue(unitNumber);
    const result = { unit, unitMoved, parent: null, intentMoved: false, pending: [] };
    if (!parent || issueKind(labelNamesOf(parent), parent.type && parent.type.name) !== 'intent') return result;
    result.parent = parent;
    const subs = await listSubIssues(parent.number);
    for (const s of subs) {
      if (issueKind(labelNamesOf(s), s.type && s.type.name) !== 'unit') continue;
      if (s.number === unitNumber || s.state === 'closed') continue;
      if (await hasMergedCodePr(s.number)) continue;
      result.pending.push(s.number);
    }
    if (!result.pending.length) {
      const intentItem = await findOrAddItem(parent.node_id);
      result.intentMoved = await advanceStatus(intentItem, 'test');
    }
    return result;
  }

  return {
    config: cfg, repo,
    // 纯函数也挂在客户端上，脚本里用起来方便
    parseMarkers: (t) => parseMarkers(t, cfg),
    parseCommand, parseIssueForm, renderTemplate, extractDate, extractIssueNumber, priorityToBusinessValue,
    statusDef: (k) => statusDef(cfg, k), statusIndex: (k) => statusIndex(cfg, k), fieldName: (k) => fieldName(cfg, k),
    allowedCommands, evaluateApproval, issueKind, labelNamesOf, formatTime, validateUnitsDoc,
    renderUnitBody: (u, n, b, d) => renderUnitBody(u, n, b, d, cfg),
    // GitHub 操作
    getProject, findOrAddItem, findItem, getItemValues, valueOf, getStatusKey,
    setField, setFields, setStatus, advanceStatus, listItemsByStatus,
    isTeamMember, comment, getIssue, listLabelNames, addLabels, removeLabel, clearGateLabels,
    getParentIssue, listSubIssues, addSubIssue, createIssue, hasMergedCodePr, handleUnitMerged,
  };
}

module.exports = {
  create, loadConfig,
  STATUS_KEY, BOT_MARK, GATE_LABEL_PREFIX, COMMANDS,
  markerRegex, parseMarkers, parseCommand, renderTemplate, parseIssueForm, extractDate, extractIssueNumber,
  priorityToBusinessValue, findOption, statusOptions, statusDef, statusKeyFromName, statusIndex, fieldDef,
  fieldName, resolveOptionName, statusSideFields, sortIterations, pickIteration, allowedCommands,
  evaluateApproval, issueKind, labelNamesOf, formatTime, renderUnitBody, validateUnitsDoc,
};
