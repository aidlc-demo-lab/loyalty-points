#!/usr/bin/env python3
"""AI-DLC 本地 AI runner：读取 GitHub Issue 与 Project 状态 → 调用 AI 执行当前阶段 → 推送 PR → 更新看板。

只依赖 Python 3.11+ 标准库；通过子进程调用 `gh`（GitHub CLI）、`git` 和 `kiro-cli`。

常用命令：
  python tools/aidlc.py run <N>                    # 按 issue #N 当前状态执行下一个 AI 阶段（默认 Kiro）
  python tools/aidlc.py run <N> --dry-run          # 只打印 prompt 和计划执行的 gh/git 操作
  python tools/aidlc.py run <N> --dry-run --offline  # 不连 GitHub，用假 issue 演练
  python tools/aidlc.py run <N> --agent copilot    # 不调 Kiro，改为指派给 GitHub Copilot（企业 GHEC 环境）
  python tools/aidlc.py finalize <N>               # Copilot 开好产物 PR 后，补标签/标记并把 Intent 推进到 Gate
  python tools/aidlc.py status <N>                 # 查看 issue 在看板上的字段

约定见仓库根目录 README.md 与 aidlc/rules/aidlc-core.md；配置来自 .github/aidlc/aidlc.config.json。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shlex
import shutil
import signal
# 通过参数列表调用 gh / git / openssl / kiro-cli 等本机 CLI（不使用 shell=True）
import subprocess  # nosec B404
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
PROMPTS_DIR = ROOT / "tools" / "prompts"
RUNNER_MARK = "<!-- aidlc-runner stage={stage} -->"
BOT_MARK = "<!-- aidlc-bot -->"
GATE_COMMANDS = ("/approve", "/changes", "/reject", "/accept-as-is", "/done")
DOC_STAGE_BY_STATUS = {"intake": "ideation", "ideation_ai": "ideation", "req_ai": "requirements", "design_ai": "design"}
PRIOR_STAGES = {"ideation": [], "requirements": ["ideation"], "design": ["ideation", "requirements"], "code": ["requirements", "design"]}
ALLOWED_CODE_PATHS = ("app/", "tests/", "requirements.txt")


class RunnerError(Exception):
    """可预期的错误：打印中文说明后以非 0 退出。"""


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------

def step(msg: str) -> None:
    print(f"\n==> {msg}", flush=True)


def info(msg: str) -> None:
    print(f"    {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"[警告] {msg}", flush=True)


def plan(msg: str) -> None:
    print(f"[dry-run] {msg}", flush=True)


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

class Config:
    def __init__(self, data: dict, path: Path):
        self.data = data
        self.path = path
        self.statuses = {s["key"]: s for s in data["statuses"]}
        self.fields = {f["key"]: f for f in data["fields"]}
        self.stages = data["stages"]
        self.gates = data["gates"]
        self.teams = data["teams"]
        self.conv = data["conventions"]

    @classmethod
    def load(cls, explicit: str | None) -> "Config":
        candidates = [
            Path(explicit) if explicit else None,
            Path(os.environ["AIDLC_CONFIG"]) if os.environ.get("AIDLC_CONFIG") else None,
            ROOT / ".github" / "aidlc" / "aidlc.config.json",
            ROOT.parent / "platform" / "config" / "aidlc.config.json",  # 在 sample monorepo 中直接运行时
        ]
        for p in candidates:
            if p and p.exists():
                return cls(json.loads(p.read_text(encoding="utf-8")), p)
        raise RunnerError("找不到 aidlc.config.json（应在 .github/aidlc/aidlc.config.json），可用 --config 指定。")

    # --- 名称/选项解析（不硬编码中文选项名） ---
    def status_name(self, key: str) -> str:
        return self.statuses[key]["name"]

    def status_key_by_name(self, name: str | None) -> str | None:
        for k, s in self.statuses.items():
            if s["name"] == name:
                return k
        return None

    def status_title(self, key: str) -> str:
        """去掉 emoji 前缀的状态名，如「立项分析」。"""
        return re.sub(r"^[^\w一-鿿]+", "", self.status_name(key)).strip()

    def field_name(self, key: str) -> str:
        return "Status" if key == "status" else self.fields[key]["name"]

    def option_name(self, key: str, value: str) -> str:
        """按 value（优先）或 name 找到字段选项名。"""
        if key == "status":
            return self.status_name(value)
        f = self.fields[key]
        for o in f.get("options", []):
            if o.get("value") == value or o["name"] == value:
                return o["name"]
        raise RunnerError(f"字段「{f['name']}」没有选项 {value!r}")

    def option_value(self, key: str, name: str | None) -> str | None:
        for o in self.fields[key].get("options", []):
            if o["name"] == name:
                return o.get("value", o["name"])
        return name

    def role_label(self, team_key: str) -> str:
        return self.teams[team_key]["role_label"]

    def approver_label(self, approver: str | None) -> str:
        if not approver:
            return "—"
        return "+".join(self.role_label(t) for t in approver.split("+"))

    def intent_dir(self, n: int) -> str:
        return self.conv["intent_dir"].replace("{number}", str(n))

    def stage_dir(self, n: int, stage: str) -> str:
        return f"{self.intent_dir(n)}/{self.stages[stage]['dir']}"

    def artifact_branch(self, n: int, stage: str) -> str:
        return self.conv["artifact_branch"].replace("{number}", str(n)).replace("{stage}", stage)

    def code_branch(self, n: int) -> str:
        return self.conv["code_branch"].replace("{number}", str(n))

    def marker(self, name: str, **kw: Any) -> str:
        s = self.conv[name]
        for k, v in kw.items():
            s = s.replace("{" + k + "}", str(v))
        return s

    def max_bolts(self) -> int:
        return int(self.fields.get("bolt", {}).get("iteration", {}).get("count", 6))


# ---------------------------------------------------------------------------
# 子进程
# ---------------------------------------------------------------------------

class Shell:
    def __init__(self, dry_run: bool, offline: bool):
        self.dry_run = dry_run
        self.offline = offline
        self.app_token: str | None = None   # GitHub App 安装令牌（AI 身份）；None = 用本人 gh 令牌
        self.secrets: list[str] = []

    def mask(self, s: str) -> str:
        for sec in self.secrets:
            if sec:
                s = s.replace(sec, "***")
        return s

    def run(self, cmd: list[str], *, input: str | None = None, write: bool = False, as_app: bool | None = None,
            check: bool = True, cwd: Path = ROOT, timeout: int | None = 300) -> subprocess.CompletedProcess:
        """write=True 的命令在 dry-run 下只打印不执行。

        gh 命令：as_app=None 时写操作用 App 令牌（AI 身份）、读操作用本人令牌；as_app=True/False 强制指定。
        """
        if write and self.dry_run:
            shown = shlex.join(cmd)
            if input is not None:
                preview = input if len(input) < 1500 else input[:1500] + "\n…（已截断）"
                shown += "  <<'STDIN'\n" + preview + "\nSTDIN"
            plan(self.mask(shown))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if self.offline and cmd and cmd[0] == "gh":
            raise RunnerError(f"--offline 模式下不应调用 gh：{shlex.join(cmd)}")
        env = None
        use_app = write if as_app is None else as_app
        if cmd and cmd[0] == "gh" and self.app_token and use_app:
            env = {**os.environ, "GH_TOKEN": self.app_token}
            env.pop("GITHUB_TOKEN", None)
        try:
            # cmd 由 runner 代码构造（gh / git 与固定子命令），以列表形式执行，不经过 shell
            p = subprocess.run(cmd, input=input, text=True, capture_output=True, cwd=cwd, timeout=timeout, env=env,  # nosec B603
                               stdin=subprocess.DEVNULL if input is None else None)
        except FileNotFoundError:
            raise RunnerError(f"找不到命令 {cmd[0]}，请先安装。")
        except subprocess.TimeoutExpired:
            raise RunnerError(self.mask(f"命令超时：{shlex.join(cmd[:4])} …"))
        if check and p.returncode != 0:
            raise RunnerError(self.mask(f"命令失败（退出码 {p.returncode}）：{shlex.join(cmd[:6])}\n"
                                        f"{(p.stderr or p.stdout).strip()}"))
        return p


# ---------------------------------------------------------------------------
# GitHub App 身份（AI 作者 = aidlc-bot，人负责审批）
# ---------------------------------------------------------------------------

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class AppAuth:
    """用 GitHub App 私钥在本地换取安装令牌（仅标准库 + openssl）。

    环境变量：AIDLC_APP_ID（App ID 或 Client ID）、AIDLC_APP_KEY_FILE（.pem 私钥路径）、
    可选 AIDLC_GITHUB_API（默认按仓库 host 推断，github.com → https://api.github.com）。
    """

    def __init__(self, api_base: str):
        self.app_id = os.environ.get("AIDLC_APP_ID", "").strip()
        self.key_file = os.path.expanduser(os.environ.get("AIDLC_APP_KEY_FILE", "").strip())
        self.api_base = os.environ.get("AIDLC_GITHUB_API", api_base).rstrip("/")
        if not self.api_base.lower().startswith("https://"):
            raise RunnerError(f"AIDLC_GITHUB_API 必须是 https:// 地址：{self.api_base}")
        self.token: str | None = None
        self.slug: str | None = None
        self.bot_login: str | None = None
        self.bot_email: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self.app_id and self.key_file)

    def _jwt(self) -> str:
        if not Path(self.key_file).is_file():
            raise RunnerError(f"AIDLC_APP_KEY_FILE 指向的私钥文件不存在：{self.key_file}")
        now_s = int(time.time())
        header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        iss: Any = int(self.app_id) if self.app_id.isdigit() else self.app_id
        payload = _b64url(json.dumps({"iat": now_s - 60, "exp": now_s + 540, "iss": iss}).encode())
        signing_input = f"{header}.{payload}".encode()
        try:
            openssl = shutil.which("openssl")
            if openssl is None:
                raise FileNotFoundError("openssl")
            # 参数列表形式调用（不经过 shell），私钥路径作为单个参数传入
            p = subprocess.run([openssl, "dgst", "-sha256", "-sign", self.key_file],  # nosec B603
                               input=signing_input, capture_output=True, timeout=30)
        except FileNotFoundError:
            raise RunnerError("找不到 openssl，无法为 GitHub App 签名 JWT。")
        if p.returncode != 0:
            raise RunnerError("openssl 签名失败：" + p.stderr.decode(errors="replace").strip())
        return f"{header}.{payload}.{_b64url(p.stdout)}"

    def _api(self, method: str, path: str, auth: str) -> dict:
        req = urllib.request.Request(self.api_base + path, method=method, headers={
            "Accept": "application/vnd.github+json", "Authorization": f"Bearer {auth}",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "aidlc-runner"})
        try:
            # api_base 已在 __init__ 中校验为 https://，不会打开 file:// 等其他 scheme
            with urllib.request.urlopen(req, timeout=30) as r:  # nosec B310  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raise RunnerError(f"GitHub App API {method} {path} 失败：HTTP {e.code} {e.read().decode(errors='replace')[:300]}")
        except urllib.error.URLError as e:
            raise RunnerError(f"无法访问 {self.api_base}：{e.reason}")

    def mint(self, owner: str) -> str:
        if self.token:
            return self.token
        jwt = self._jwt()
        inst = None
        for path in (f"/orgs/{owner}/installation", f"/users/{owner}/installation"):
            try:
                inst = self._api("GET", path, jwt)
                break
            except RunnerError as e:
                last = e
        if not inst:
            raise RunnerError(f"GitHub App 没有安装到 {owner}：{last}")
        self.token = self._api("POST", f"/app/installations/{inst['id']}/access_tokens", jwt)["token"]
        self.slug = self._api("GET", "/app", jwt)["slug"]
        self.bot_login = f"{self.slug}[bot]"
        user = self._api("GET", f"/users/{urllib.parse.quote(self.bot_login)}", self.token)
        self.bot_email = f"{user['id']}+{self.bot_login}@users.noreply.github.com"
        return self.token


# ---------------------------------------------------------------------------
# GitHub 访问（gh CLI）
# ---------------------------------------------------------------------------

PROJECT_QUERY = """
query($login: String!, $number: Int!) {
  repositoryOwner(login: $login) {
    ... on Organization { projectV2(number: $number) { ...P } }
    ... on User { projectV2(number: $number) { ...P } }
  }
}
fragment P on ProjectV2 {
  id title url
  fields(first: 50) { nodes {
    ... on ProjectV2Field { id name dataType }
    ... on ProjectV2SingleSelectField { id name dataType options { id name } }
    ... on ProjectV2IterationField { id name dataType }
  } }
}
"""

ISSUE_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      id number title body url state
      labels(first: 50) { nodes { name } }
      parent { number }
      comments(last: 100) { nodes { author { login } body createdAt url } }
      projectItems(first: 20) { nodes {
        id project { id }
        fieldValues(first: 50) { nodes {
          ... on ProjectV2ItemFieldSingleSelectValue { name field { ... on ProjectV2FieldCommon { name } } }
          ... on ProjectV2ItemFieldTextValue { text field { ... on ProjectV2FieldCommon { name } } }
          ... on ProjectV2ItemFieldNumberValue { number field { ... on ProjectV2FieldCommon { name } } }
          ... on ProjectV2ItemFieldDateValue { date field { ... on ProjectV2FieldCommon { name } } }
          ... on ProjectV2ItemFieldIterationValue { title field { ... on ProjectV2FieldCommon { name } } }
        } }
      } }
    }
  }
}
"""

SET_FIELD_MUTATION = """
mutation($project: ID!, $item: ID!, $field: ID!, $value: ProjectV2FieldValue!) {
  updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item, fieldId: $field, value: $value}) {
    projectV2Item { id }
  }
}
"""

ADD_ITEM_MUTATION = """
mutation($project: ID!, $content: ID!) {
  addProjectV2ItemById(input: {projectId: $project, contentId: $content}) { item { id } }
}
"""


@dataclass
class Issue:
    number: int
    node_id: str
    title: str
    body: str
    url: str
    labels: list[str]
    comments: list[dict]
    parent_number: int | None
    item_id: str | None = None
    values: dict[str, Any] = field(default_factory=dict)

    @property
    def kind(self) -> str:
        if "aidlc:intent" in self.labels:
            return "intent"
        if "aidlc:unit" in self.labels:
            return "unit"
        if "aidlc:incident" in self.labels:
            return "incident"
        return "other"


class GitHub:
    """真实 GitHub：读操作总是执行；写操作在 dry-run 下只打印。"""

    def __init__(self, sh: Shell, cfg: Config):
        self.sh = sh
        self.cfg = cfg
        self._repo: dict | None = None
        self._project: dict | None = None

    # --- 基础 ---
    def graphql(self, query: str, variables: dict, write: bool = False) -> dict:
        body = json.dumps({"query": query, "variables": variables}, ensure_ascii=False)
        p = self.sh.run(["gh", "api", "graphql", "--input", "-"], input=body, write=write, as_app=True)
        if write and self.sh.dry_run:
            return {}
        data = json.loads(p.stdout or "{}")
        if data.get("errors"):
            raise RunnerError("GraphQL 错误：" + "; ".join(e.get("message", "") for e in data["errors"]))
        return data.get("data", {})

    def repo(self) -> dict:
        if self._repo is None:
            p = self.sh.run(["gh", "repo", "view", "--json", "nameWithOwner,url,defaultBranchRef"])
            d = json.loads(p.stdout)
            self._repo = {"full": d["nameWithOwner"], "url": d["url"],
                          "default_branch": (d.get("defaultBranchRef") or {}).get("name") or "main"}
        return self._repo

    def variable(self, name: str) -> str | None:
        if os.environ.get(name):
            return os.environ[name]
        p = self.sh.run(["gh", "variable", "get", name], check=False)
        return p.stdout.strip() or None if p.returncode == 0 else None

    # --- Project ---
    def project(self) -> dict:
        if self._project is not None:
            return self._project
        owner = self.variable("AIDLC_PROJECT_OWNER")
        number = self.variable("AIDLC_PROJECT_NUMBER")
        if not owner or not number:
            raise RunnerError("缺少 AIDLC_PROJECT_OWNER / AIDLC_PROJECT_NUMBER（repo variables 或环境变量）。")
        d = self.graphql(PROJECT_QUERY, {"login": owner, "number": int(number)})
        proj = (d.get("repositoryOwner") or {}).get("projectV2")
        if not proj:
            raise RunnerError(f"找不到 Project {owner}#{number}（gh 令牌需要 project 权限：gh auth refresh -s project）。")
        fields = {}
        for n in proj["fields"]["nodes"]:
            if n and n.get("name"):
                fields[n["name"]] = {"id": n["id"], "type": n.get("dataType"),
                                     "options": {o["name"]: o["id"] for o in n.get("options", [])}}
        self._project = {"id": proj["id"], "title": proj["title"], "url": proj["url"], "fields": fields,
                         "owner": owner, "number": int(number)}
        return self._project

    def issue(self, number: int) -> Issue:
        owner, name = self.repo()["full"].split("/")
        d = self.graphql(ISSUE_QUERY, {"owner": owner, "name": name, "number": number})
        i = (d.get("repository") or {}).get("issue")
        if not i:
            raise RunnerError(f"找不到 issue #{number}（注意：PR 编号不是 issue）。")
        issue = Issue(
            number=i["number"], node_id=i["id"], title=i["title"], body=i.get("body") or "", url=i["url"],
            labels=[l["name"] for l in i["labels"]["nodes"]],
            comments=[{"author": (c.get("author") or {}).get("login", "ghost"), "body": c.get("body") or "",
                       "createdAt": c["createdAt"], "url": c["url"]} for c in i["comments"]["nodes"]],
            parent_number=(i.get("parent") or {}).get("number"),
        )
        pid = self.project()["id"]
        for it in i["projectItems"]["nodes"]:
            if it["project"]["id"] == pid:
                issue.item_id = it["id"]
                for v in it["fieldValues"]["nodes"]:
                    if not v or not v.get("field"):
                        continue
                    val = next((v[k] for k in ("name", "text", "number", "date", "title") if k in v), None)
                    issue.values[v["field"]["name"]] = val
        return issue

    def ensure_item(self, issue: Issue) -> str:
        if issue.item_id:
            return issue.item_id
        warn(f"issue #{issue.number} 不在看板里，将加入 Project。")
        d = self.graphql(ADD_ITEM_MUTATION, {"project": self.project()["id"], "content": issue.node_id}, write=True)
        issue.item_id = ((d.get("addProjectV2ItemById") or {}).get("item") or {}).get("id") or "DRY-RUN-ITEM"
        return issue.item_id

    def set_field(self, issue: Issue, field_key: str, value: Any) -> None:
        """按 config key 设置字段。单选字段 value 可为选项 value 或 name。"""
        cfg = self.cfg
        fname = cfg.field_name(field_key)
        proj = self.project()
        f = proj["fields"].get(fname)
        if not f:
            warn(f"Project 中没有字段「{fname}」，跳过。")
            return
        if f["options"]:
            oname = cfg.option_name(field_key, value)
            oid = f["options"].get(oname)
            if not oid:
                warn(f"字段「{fname}」没有选项「{oname}」，跳过。")
                return
            gval, shown = {"singleSelectOptionId": oid}, oname
        elif f["type"] == "NUMBER":
            gval, shown = {"number": float(value)}, value
        else:
            gval, shown = {"text": str(value)}, value
        info(f"看板字段 {fname} = {shown}")
        item = self.ensure_item(issue)
        self.graphql(SET_FIELD_MUTATION, {"project": proj["id"], "item": item, "field": f["id"], "value": gval}, write=True)
        issue.values[fname] = shown

    def set_status(self, issue: Issue, key: str, **overrides: Any) -> None:
        """同时设置 Status 及其附带的 Phase / Waiting On / Approver Role（与 lib.js setStatus 一致）。"""
        s = self.cfg.statuses[key]
        side = {"phase": s["phase"], "waiting_on": s["waiting_on"], "approver_role": s["approver"] or "none"}
        side.update(overrides)
        self.set_field(issue, "status", key)
        for k, v in side.items():
            if v is not None:
                self.set_field(issue, k, v)

    # --- issue / PR ---
    def comment(self, number: int, body: str) -> None:
        self.sh.run(["gh", "issue", "comment", str(number), "--body-file", "-"], input=body, write=True)

    def edit_issue_labels(self, number: int, add: list[str] = (), remove: list[str] = ()) -> None:
        for l in add:
            self.sh.run(["gh", "issue", "edit", str(number), "--add-label", l], write=True)
        for l in remove:
            self.sh.run(["gh", "issue", "edit", str(number), "--remove-label", l], write=True, check=False)

    def assign_copilot(self, number: int) -> None:
        # 指派 Copilot 用本人令牌（Copilot coding agent 需要由有 Copilot 许可的用户指派）
        self.sh.run(["gh", "issue", "edit", str(number), "--add-assignee", "@copilot"], write=True, as_app=False)

    def find_pr(self, branch: str) -> dict | None:
        p = self.sh.run(["gh", "pr", "list", "--head", branch, "--state", "open",
                         "--json", "number,url,isDraft,body,title,headRefName"])
        prs = json.loads(p.stdout or "[]")
        return prs[0] if prs else None

    def search_prs(self, text: str) -> list[dict]:
        p = self.sh.run(["gh", "pr", "list", "--state", "open", "--search", f'"{text}" in:body',
                         "--json", "number,url,isDraft,body,title,headRefName"])
        return json.loads(p.stdout or "[]")

    def pr_by_number(self, number: int) -> dict:
        p = self.sh.run(["gh", "pr", "view", str(number), "--json", "number,url,isDraft,body,title,headRefName"])
        return json.loads(p.stdout)

    def create_pr(self, branch: str, base: str, title: str, body: str, labels: list[str], draft: bool) -> dict:
        cmd = ["gh", "pr", "create", "--base", base, "--head", branch, "--title", title, "--body-file", "-"]
        for l in labels:
            cmd += ["--label", l]
        if draft:
            cmd.append("--draft")
        p = self.sh.run(cmd, input=body, write=True)
        url = (p.stdout or "").strip().splitlines()[-1] if p.stdout else f"<将创建的 PR：{branch}>"
        m = re.search(r"/pull/(\d+)", url)
        return {"number": int(m.group(1)) if m else 0, "url": url, "isDraft": draft}

    def update_pr(self, pr: dict, title: str | None, body: str, labels: list[str]) -> None:
        cmd = ["gh", "pr", "edit", str(pr["number"]), "--body-file", "-"]
        if title:
            cmd += ["--title", title]
        for l in labels:
            cmd += ["--add-label", l]
        self.sh.run(cmd, input=body, write=True)

    def set_pr_draft(self, pr: dict, draft: bool) -> None:
        if bool(pr.get("isDraft")) == draft:
            return
        cmd = ["gh", "pr", "ready", str(pr["number"])] + (["--undo"] if draft else [])
        self.sh.run(cmd, write=True, check=False)

    def pr_review_feedback(self, pr_number: int, since: str | None) -> list[str]:
        """代码 PR 上的 Review 意见（changes requested / 评论 / 行内评论）。"""
        out: list[str] = []
        p = self.sh.run(["gh", "pr", "view", str(pr_number), "--json", "reviews"], check=False)
        for r in json.loads(p.stdout or "{}").get("reviews", []):
            if since and r.get("submittedAt", "") <= since:
                continue
            if r.get("state") in ("CHANGES_REQUESTED", "COMMENTED") and (r.get("body") or "").strip():
                out.append(f"- PR Review（{r['state']}）@{(r.get('author') or {}).get('login', '?')}：{r['body'].strip()}")
        p = self.sh.run(["gh", "api", f"repos/{self.repo()['full']}/pulls/{pr_number}/comments", "--paginate"], check=False)
        try:
            for c in json.loads(p.stdout or "[]"):
                if since and c.get("created_at", "") <= since:
                    continue
                out.append(f"- 行内评论 @{c['user']['login']} `{c.get('path')}`"
                           f"{':' + str(c.get('line')) if c.get('line') else ''}：{c['body'].strip()}")
        except (json.JSONDecodeError, KeyError, TypeError):
            pass
        return out


class FakeGitHub(GitHub):
    """--offline：不访问网络，用一个假的 issue 演练流程（所有写操作只打印）。"""

    def __init__(self, sh: Shell, cfg: Config, kind: str, status_key: str):
        super().__init__(sh, cfg)
        self.kind = kind
        self.status_key = status_key

    def graphql(self, query: str, variables: dict, write: bool = False) -> dict:
        plan("gh api graphql  # " + query.strip().split("(")[0] + " " + json.dumps(variables, ensure_ascii=False)[:300])
        return {}

    def repo(self) -> dict:
        return {"full": "your-org/loyalty-points", "url": "https://github.com/your-org/loyalty-points",
                "default_branch": "main"}

    def variable(self, name: str) -> str | None:
        return os.environ.get(name) or {"AIDLC_PROJECT_OWNER": "your-org", "AIDLC_PROJECT_NUMBER": "1",
                                         "AIDLC_AI_AGENT": "Kiro"}.get(name)

    def project(self) -> dict:
        fields = {"Status": {"id": "F_status", "type": "SINGLE_SELECT",
                             "options": {s["name"]: f"O_{s['key']}" for s in self.cfg.data["statuses"]}}}
        for f in self.cfg.data["fields"]:
            fields[f["name"]] = {"id": f"F_{f['key']}", "type": f["type"],
                                 "options": {o["name"]: f"O_{o['name']}" for o in f.get("options", [])}}
        return {"id": "P_fake", "title": "会员积分系统（offline）", "url": "https://github.com/orgs/your-org/projects/1",
                "fields": fields, "owner": "your-org", "number": 1}

    def issue(self, number: int) -> Issue:
        cfg = self.cfg
        # 非初始状态时模拟一次 /changes 修订：runner 评论 → 人的修改意见与回答
        stage = "code" if self.kind == "unit" else DOC_STAGE_BY_STATUS.get(self.status_key)
        revising = self.status_key not in ("intake",) and stage is not None
        values = {"Status": cfg.status_name(self.status_key), cfg.field_name("revision"): 1 if revising else 0,
                  cfg.field_name("ai_agent"): "Kiro"}
        comments = [
            {"author": "engineering-user", "body": RUNNER_MARK.format(stage=stage) + "\n### AI 已完成……",
             "createdAt": "2026-12-03T07:00:00Z", "url": "#"},
            {"author": "business-user", "body": "Q1: B（12 个月过期）", "createdAt": "2026-12-03T07:30:00Z", "url": "#"},
            {"author": "business-user", "body": "/changes 请补充积分过期前的提醒规则", "createdAt": "2026-12-03T08:00:00Z",
             "url": "#"},
            {"author": "aidlc-bot[bot]", "body": BOT_MARK + " 已记录修改意见", "createdAt": "2026-12-03T08:00:05Z",
             "url": "#"},
        ] if revising else []
        if self.kind == "unit":
            return Issue(number=number, node_id="I_fake", title="[U1] 积分累积",
                         body=("> 本 Unit 由 AI-DLC「设计&Bolt评审」通过后，根据 `units.json` 自动创建。\n\n"
                               "**所属 Intent**：#1\n**Unit ID**：U1　**Bolt**：1　**复杂度**：M\n\n### 描述\n"
                               "会员每消费 1 元累积 1 积分；提供 `POST /points/earn` 与 `GET /members/{id}/points`。\n\n"
                               "### 关联用户故事\n- US1.1\n\n### 依赖\n- 无\n\n### 完成定义（DoD）\n- [ ] 接口与测试通过\n\n"
                               "AIDLC-Intent: #1"),
                         url=f"https://github.com/your-org/loyalty-points/issues/{number}",
                         labels=["aidlc:unit"], comments=comments, parent_number=1, item_id="PVTI_fake", values=values)
        return Issue(number=number, node_id="I_fake", title="会员消费累积积分、积分兑换优惠券",
                     body=("### 业务背景\n门店会员复购率低，希望通过积分激励提升复购。\n\n"
                           "### 期望结果\n会员消费累积积分，积分可兑换优惠券；会员可查询积分余额与明细。\n\n"
                           "### 优先级\n高\n\n### 期望上线时间\n2027-01-31"),
                     url=f"https://github.com/your-org/loyalty-points/issues/{number}",
                     labels=["aidlc:intent"],
                     comments=comments,
                     parent_number=None, item_id="PVTI_fake", values=values)

    def find_pr(self, branch: str) -> dict | None:
        return None

    def search_prs(self, text: str) -> list[dict]:
        return []

    def pr_review_feedback(self, pr_number: int, since: str | None) -> list[str]:
        return []


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------

class Git:
    def __init__(self, sh: Shell):
        self.sh = sh

    def out(self, *args: str, check: bool = True) -> str:
        return self.sh.run(["git", *args], check=check).stdout.strip()

    def write(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return self.sh.run(["git", *args], write=True, check=check, timeout=600)

    def current_branch(self) -> str:
        return self.out("rev-parse", "--abbrev-ref", "HEAD")

    def head(self) -> str:
        return self.out("rev-parse", "HEAD")

    def dirty_files(self) -> list[str]:
        out = self.sh.run(["git", "status", "--porcelain", "-uall"]).stdout
        files = []
        for line in out.splitlines():
            if len(line) > 3:
                path = line[3:]
                if " -> " in path:
                    path = path.split(" -> ", 1)[1]
                files.append(path.strip('"'))
        return files

    def remote_branch_exists(self, branch: str) -> bool:
        if self.sh.offline:
            return False
        return bool(self.out("ls-remote", "--heads", "origin", branch, check=False))

    def ref_exists(self, ref: str) -> bool:
        return self.sh.run(["git", "rev-parse", "--verify", "--quiet", ref], check=False).returncode == 0

    def ls_tree(self, ref: str, path: str) -> list[str]:
        if not self.ref_exists(ref):
            return []
        out = self.out("ls-tree", "-r", "--name-only", ref, "--", path, check=False)
        return [l for l in out.splitlines() if l]

    def show(self, ref: str, path: str) -> str | None:
        p = self.sh.run(["git", "show", f"{ref}:{path}"], check=False)
        return p.stdout if p.returncode == 0 else None


# ---------------------------------------------------------------------------
# 问题文件 / 产物解析
# ---------------------------------------------------------------------------

Q_HEADING = re.compile(r"^##\s*Q(\d+)\.\s*(.*)$", re.M)
ANSWER_LINE = re.compile(r"^\[Answer\]:[ \t]*(.*)$", re.M)
OPTION_LINE = re.compile(r"^\s*([A-Z])\.\s+(.+)$", re.M)
SUMMARY_RE = re.compile(r"^>\s*\*\*摘要\*\*\s*[：:]\s*(.+?)(?=\n(?!>)|\Z)", re.M | re.S)


def parse_questions(text: str) -> list[dict]:
    heads = list(Q_HEADING.finditer(text or ""))
    qs = []
    for i, m in enumerate(heads):
        block = text[m.end(): heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        ans = ANSWER_LINE.search(block)
        answer = ans.group(1).strip() if ans else ""
        role = re.match(r"\s*\[([^\]]+)\]", m.group(2))
        qs.append({"no": int(m.group(1)), "title": m.group(2).strip(), "role": role.group(1) if role else "",
                   "options": [f"{o.group(1)}. {o.group(2).strip()}" for o in OPTION_LINE.finditer(block)],
                   "answer": answer, "answered": bool(answer)})
    return qs


def extract_summary(text: str | None) -> str:
    if not text:
        return ""
    m = SUMMARY_RE.search(text)
    if not m:
        return ""
    return re.sub(r"\s*\n>\s*", " ", m.group(1)).strip()


def validate_units(text: str | None, max_bolts: int) -> list[str]:
    """校验 units.json 是否符合自动化契约（sample 仓库 docs/contract.md）中的 schema，返回错误列表。"""
    if text is None:
        return ["缺少 units.json"]
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as e:
        return [f"units.json 不是合法 JSON：{e}"]
    errs: list[str] = []
    units, bolts = doc.get("units"), doc.get("bolts")
    if not isinstance(units, list) or not units:
        return ["units.json 缺少非空的 units 数组"]
    if not isinstance(bolts, list) or not bolts:
        errs.append("units.json 缺少非空的 bolts 数组")
        bolts = []
    ids: dict[str, dict] = {}
    for i, u in enumerate(units):
        where = f"units[{i}]"
        for k, typ in (("id", str), ("title", str), ("description", str), ("stories", list), ("depends_on", list),
                       ("bolt", int), ("complexity", str), ("definition_of_done", list)):
            if not isinstance(u.get(k), typ) or isinstance(u.get(k), bool):
                errs.append(f"{where}.{k} 缺失或类型不对（应为 {typ.__name__}）")
        uid = u.get("id")
        if isinstance(uid, str):
            if not re.fullmatch(r"U\d+", uid):
                errs.append(f"{where}.id={uid!r} 应形如 U1")
            if uid in ids:
                errs.append(f"Unit id 重复：{uid}")
            ids[uid] = u
        if u.get("complexity") not in ("S", "M", "L", "XL"):
            errs.append(f"{where}.complexity 应为 S/M/L/XL")
        if isinstance(u.get("bolt"), int) and not 1 <= u["bolt"] <= max_bolts:
            errs.append(f"{where}.bolt={u['bolt']} 超出 1..{max_bolts}")
        if isinstance(u.get("definition_of_done"), list) and not u["definition_of_done"]:
            errs.append(f"{where}.definition_of_done 不能为空")
    for uid, u in ids.items():
        for d in u.get("depends_on") or []:
            if d not in ids:
                errs.append(f"{uid} 依赖了不存在的 Unit {d}")
            elif isinstance(ids[d].get("bolt"), int) and isinstance(u.get("bolt"), int) and ids[d]["bolt"] > u["bolt"]:
                errs.append(f"{uid}（Bolt {u['bolt']}）依赖的 {d} 排在更晚的 Bolt {ids[d]['bolt']}")
    # 环检测
    state: dict[str, int] = {}

    def visit(n: str, path: list[str]) -> None:
        if state.get(n) == 1:
            errs.append("依赖存在环：" + " → ".join(path + [n]))
            return
        if state.get(n) == 2 or n not in ids:
            return
        state[n] = 1
        for d in ids[n].get("depends_on") or []:
            visit(d, path + [n])
        state[n] = 2

    for n in ids:
        visit(n, [])
    seen_bolts = set()
    for i, b in enumerate(bolts):
        for k, typ in (("bolt", int), ("units", list), ("goal", str), ("definition_of_done", list),
                       ("walking_skeleton", bool)):
            if not isinstance(b.get(k), typ):
                errs.append(f"bolts[{i}].{k} 缺失或类型不对（应为 {typ.__name__}）")
        bn = b.get("bolt")
        seen_bolts.add(bn)
        for uid in b.get("units") or []:
            if uid not in ids:
                errs.append(f"bolts[{i}] 引用了不存在的 Unit {uid}")
            elif ids[uid].get("bolt") != bn:
                errs.append(f"{uid}.bolt={ids[uid].get('bolt')} 与 bolts[{i}].bolt={bn} 不一致")
    for uid, u in ids.items():
        if bolts and u.get("bolt") not in seen_bolts:
            errs.append(f"{uid} 的 bolt={u.get('bolt')} 在 bolts 中没有定义")
    return errs


# ---------------------------------------------------------------------------
# prompt 渲染
# ---------------------------------------------------------------------------

def render_template(text: str, values: dict[str, Any]) -> str:
    """只替换已知的 {name} 占位符，JSON 示例里的花括号保持原样。"""
    return re.sub(r"\{([a-z_]+)\}", lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), text)


def load_prompt(name: str) -> str:
    p = PROMPTS_DIR / f"{name}.md"
    if not p.exists():
        raise RunnerError(f"缺少 prompt 模板：{p}")
    return p.read_text(encoding="utf-8")


def is_bot_or_runner(c: dict) -> bool:
    return (BOT_MARK in c["body"] or "<!-- aidlc-runner" in c["body"]
            or c["author"].endswith("[bot]") or c["author"] in ("github-actions", "aidlc-bot"))


def collect_issue_feedback(issue: Issue, stage: str, revision: int) -> tuple[list[str], list[str], str | None]:
    """返回 (修改意见 /changes, 其他人类评论, 上次 runner 评论时间)。

    取本阶段上一次 runner 评论之后的人类评论；若从未有 runner 评论但 Revision>0，则取全部 /changes。
    """
    mark = RUNNER_MARK.format(stage=stage)
    idx = max((i for i, c in enumerate(issue.comments) if mark in c["body"]), default=-1)
    since = issue.comments[idx]["createdAt"] if idx >= 0 else None
    window = issue.comments[idx + 1:] if idx >= 0 else (issue.comments if revision > 0 else [])
    changes, others = [], []
    for c in window:
        if is_bot_or_runner(c):
            continue
        body = c["body"].strip()
        line = f"- @{c['author']}（{c['createdAt']}）：{body}"
        if body.startswith("/changes"):
            changes.append(line)
        elif body.startswith(GATE_COMMANDS):
            continue
        elif idx >= 0:
            others.append(line)
    return changes, others, since


ANSWER_RE = re.compile(r"^\s*Q(\d+)\s*[:：]\s*(.+)$", re.M)


def collect_answers(issue: Issue) -> str:
    """整个 issue 历史里人在评论中给出的答案（`Q2: B`）。跨阶段累积：上一个 Gate 上回答的问题，
    下一阶段的 AI 也必须看到（否则会出现"问题已回答但 AI 仍当作未决"的断档）。"""
    rows = []
    for c in issue.comments:
        if is_bot_or_runner(c):
            continue
        for m in ANSWER_RE.finditer(c["body"]):
            rows.append(f"- Q{m.group(1)}: {m.group(2).strip()}　（@{c['author']}，{c['createdAt']}）")
    if not rows:
        return ""
    return ("\n\n#### Issue 评论中已给出的答案（全部历史，含之前阶段的问题；同一问题以最后一次为准）\n"
            "这些答案优先于产物中的 `[假设]`。若对应的是上游阶段 questions.md 的问题，请在本阶段产物中按答案落实，"
            "不要再把它们列为待定。\n" + "\n".join(rows))


def render_feedback(revision: int, changes: list[str], others: list[str], extra: list[str] = (),
                    code: bool = False) -> str:
    if not (changes or others or extra):
        if revision > 0 and code:
            return (f"这是第 {revision} 次修订，但没有找到新的 Review 意见文字。请检查现有代码与测试，"
                    "对照 Unit 的完成定义（DoD）补齐缺口。")
        if revision > 0:
            return (f"这是第 {revision} 次修订，但没有找到新的修改意见文字。请检查已有产物与 questions.md 中"
                    "已填写的 `[Answer]:`，据此完善产物并消除相应的 `[假设]`。")
        return "（无。这是本阶段首次生成。）"
    if revision > 0 and code:
        head = (f"这是第 {revision} 次修订。分支上已有上一版代码，请在其基础上逐条落实以下 Review 意见，"
                "并在最终总结里逐条说明如何处理。")
    elif revision > 0:
        head = (f"这是第 {revision} 次修订。请在已有产物基础上修改，逐条落实以下意见，并在相关产物末尾的"
                "`## 修订记录` 小节写明本次改了什么。")
    else:
        head = "以下是人对本阶段的补充输入："
    parts = [head]
    if changes:
        parts += ["", "#### 修改意见（/changes）", *changes]
    if extra:
        parts += ["", "#### PR Review 意见", *extra]
    if others:
        parts += ["", "#### Issue 评论中的补充说明" if code else
                  "#### Issue 评论中的回答与讨论（对问题的回答请写回 questions.md 对应的 `[Answer]:`）", *others]
    return "\n".join(parts)


def fence(text: str) -> str:
    """把 issue 正文围起来，避免其中的标题与 prompt 结构混淆。"""
    return "~~~~markdown\n" + (text.strip() or "（空）") + "\n~~~~"


def file_list(paths: list[str]) -> str:
    return "\n".join(f"- `{p}`" for p in paths) if paths else "（无）"


# ---------------------------------------------------------------------------
# Kiro
# ---------------------------------------------------------------------------

def kiro_command(prompt: str, model: str | None) -> list[str]:
    cmd = [os.environ.get("AIDLC_KIRO_BIN", "kiro-cli"), "chat", "--no-interactive", "--trust-all-tools",
           "--trust-workspace"]
    if model:
        cmd += ["--model", model]
    return cmd + [prompt]


def run_kiro(prompt: str, timeout_min: int, model: str | None) -> list[str]:
    """运行 Kiro，实时输出到控制台，返回最后的输出行。"""
    cmd = kiro_command(prompt, model)
    if not shutil.which(cmd[0]):
        raise RunnerError(f"找不到 {cmd[0]}，请先安装并登录 Kiro CLI（kiro-cli login）。")
    info(f"启动 Kiro（超时 {timeout_min} 分钟，工作目录 {ROOT}）……")
    print("-" * 72, flush=True)
    # cmd = [kiro-cli, chat, 固定参数..., prompt]：列表形式执行，prompt 作为单个参数传入，不经过 shell
    proc = subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,  # nosec B603
                            stderr=subprocess.STDOUT, text=True, bufsize=1, start_new_session=True)
    tail: list[str] = []

    def pump() -> None:
        if proc.stdout is None:
            return
        for line in proc.stdout:
            sys.stdout.write("  | " + line)
            sys.stdout.flush()
            tail.append(line.rstrip("\n"))
            if len(tail) > 400:
                del tail[:200]

    t = threading.Thread(target=pump, daemon=True)
    t.start()
    try:
        rc = proc.wait(timeout=timeout_min * 60)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
        raise RunnerError(f"Kiro 运行超过 {timeout_min} 分钟，已终止。可用 --timeout 调大后重试。")
    except KeyboardInterrupt:
        os.killpg(proc.pid, signal.SIGTERM)
        raise
    t.join(timeout=5)
    print("-" * 72, flush=True)
    if rc != 0:
        raise RunnerError(f"Kiro 退出码 {rc}，请查看上面的输出。")
    return tail


def ai_summary(tail: list[str], limit: int = 20) -> str:
    noise = re.compile(r"^\s*(\[(INFO|warn|WARN|sandbox|tool|DEBUG)\]|\s*$)")
    lines = [l for l in tail if not noise.match(l)]
    return "\n".join(lines[-limit:]).strip()


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

@dataclass
class Ctx:
    cfg: Config
    sh: Shell
    gh: GitHub
    git: Git
    args: argparse.Namespace
    app: AppAuth | None = None   # 已获取令牌时为 AI（bot）身份

    @property
    def dry(self) -> bool:
        return self.sh.dry_run


def agent_name(ctx: Ctx) -> str:
    a = ctx.args.agent or ctx.gh.variable("AIDLC_AI_AGENT") or "Kiro"
    a = a.strip().lower()
    if a not in ("kiro", "copilot"):
        raise RunnerError(f"不支持的 AI agent：{a}（可选 kiro / copilot）")
    return "Kiro" if a == "kiro" else "Copilot"


def current_status(ctx: Ctx, issue: Issue) -> str | None:
    return ctx.cfg.status_key_by_name(issue.values.get("Status"))


def revision_of(ctx: Ctx, issue: Issue) -> int:
    v = issue.values.get(ctx.cfg.field_name("revision"))
    try:
        return int(float(v)) if v is not None else 0
    except (TypeError, ValueError):
        return 0


def gate_commands(ctx: Ctx, status_key: str, revision: int) -> list[str]:
    gate = ctx.cfg.gates.get(status_key) or {}
    if gate.get("command"):
        return [gate["command"]]
    cmds = ["/approve", "/changes <原因>"]
    if revision >= ctx.cfg.data.get("accept_as_is_after_revisions", 3):
        cmds.append("/accept-as-is")
    if gate.get("allow_reject"):
        cmds.append("/reject")
    return cmds


def explain_waiting(ctx: Ctx, issue: Issue, status_key: str | None) -> None:
    """当前不需要 AI：说明在等谁。"""
    cfg = ctx.cfg
    name = cfg.status_name(status_key) if status_key else "（不在看板上）"
    print(f"\n#{issue.number}「{issue.title}」当前状态：{name}")
    if status_key in cfg.gates:
        gate = cfg.gates[status_key]
        roles = "、".join(f"{cfg.role_label(t)}（team `{cfg.teams[t]['slug']}`）" for t in gate["required_teams"])
        cmds = "  ".join(f"`{c}`" for c in gate_commands(ctx, status_key, revision_of(ctx, issue)))
        print(f"现在等待人工审批，AI 不需要运行。\n  需要审批的角色：{roles}\n  在 Intent issue 下评论：{cmds}")
        if gate.get("artifact_stage"):
            print(f"  审阅产物 PR：分支 {cfg.artifact_branch(issue.number, gate['artifact_stage'])}")
    elif status_key == "gate_code":
        print("现在等待开发负责人在代码 PR 上 Review（Approve 或 Request changes），AI 不需要运行。")
    elif status_key == "gate_release":
        print("现在等待发布负责人在 GitHub Actions 的 production environment 审批部署。")
    elif status_key == "test":
        print("CI 正在构建测试 / 等待合并到 main 后触发部署流程。")
    elif status_key in ("build_ai",) and issue.kind == "intent":
        print("Intent 已进入构建阶段：请对它下面的每个 Unit 子 issue 分别运行 `python tools/aidlc.py run <Unit编号>`。")
    elif status_key == "done":
        print("已完成。")
    else:
        print("该状态下没有需要 runner 执行的 AI 阶段。")


def prepare_branch(ctx: Ctx, branch: str, base: str) -> bool:
    """切到阶段分支（已存在则复用并合入最新 main）。返回分支是否已存在于远端。"""
    git = ctx.git
    exists = git.remote_branch_exists(branch)
    if ctx.dry:
        plan(f"git fetch origin {base}" + (f" {branch}" if exists else ""))
        plan(f"git checkout -B {branch} origin/{branch} && git merge --no-edit origin/{base}" if exists
             else f"git checkout -B {branch} origin/{base}")
        return exists
    step(f"准备分支 {branch}（{'复用已有分支' if exists else '从 ' + base + ' 新建'}）")
    git.write("fetch", "origin", base, *( [branch] if exists else []))
    if git.ref_exists(f"refs/heads/{branch}") and exists:
        ahead = git.out("rev-list", "--count", f"origin/{branch}..{branch}", check=False)
        if ahead and ahead != "0":
            raise RunnerError(f"本地分支 {branch} 有 {ahead} 个未推送的提交，请先处理（push 或删除本地分支）。")
    if exists:
        git.write("checkout", "-B", branch, f"origin/{branch}")
        if git.write("merge", "--no-edit", f"origin/{base}", check=False).returncode != 0:
            git.write("merge", "--abort", check=False)
            warn(f"合入 origin/{base} 有冲突，已放弃合并；AI 将基于分支现有内容工作。")
    else:
        git.write("checkout", "-B", branch, f"origin/{base}")
    return exists


def guard_workspace(ctx: Ctx) -> str:
    if ctx.sh.offline:
        return "main"
    dirty = ctx.git.dirty_files()
    if dirty and not ctx.dry:
        raise RunnerError("工作区有未提交的改动，请先 commit 或 stash：\n  " + "\n  ".join(dirty[:20]))
    if dirty:
        warn("工作区有未提交的改动（dry-run 继续）。")
    return ctx.git.current_branch()


def manual_push(ctx: Ctx) -> bool:
    """手动推送模式（AIDLC_PUSH_MODE=manual 或 --manual-push）：runner 只 commit，由人执行 git push，
    再运行 `aidlc.py publish <N>` 完成开 PR / 更新看板。适用于本机有 pre-push 合规检查、需要人工确认推送的环境。"""
    return bool(getattr(ctx.args, "manual_push", False)) or os.environ.get("AIDLC_PUSH_MODE", "").lower() == "manual"


def pending_path(n: int) -> Path:
    return ROOT / ".git" / f"aidlc-pending-{n}.json"


def save_pending(ctx: Ctx, n: int, data: dict) -> None:
    data = {**data, "sha": ctx.git.out("rev-parse", data["branch"]), "saved_at": now()}
    pending_path(n).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    bar = "=" * 64
    print(f"\n{bar}\n⏸  需要你执行 push（手动推送模式）\n{bar}\n"
          f"  cd {ROOT}\n  git push -u origin {data['branch']}\n\n"
          f"推送完成后继续：\n  python3 tools/aidlc.py publish {n}\n{bar}")


def commit_and_push(ctx: Ctx, branch: str, allowed: Callable[[str], bool], message: str, head_before: str) -> list[str]:
    git = ctx.git
    if git.head() != head_before:
        warn("AI 自行创建了提交（规则要求它不要运行 git），已 soft reset，改动由 runner 统一提交。")
        git.write("reset", "--soft", head_before)
        git.write("reset", "-q")
    if git.current_branch() != branch:
        raise RunnerError(f"AI 运行后当前分支变成了 {git.current_branch()}（应为 {branch}），请人工检查。")
    changed = git.dirty_files()
    ok = [f for f in changed if allowed(f)]
    bad = [f for f in changed if not allowed(f)]
    if bad:
        warn("以下文件不在允许范围内，不会提交（请检查后手动处理）：\n  " + "\n  ".join(bad))
    if not ok:
        raise RunnerError("AI 没有在允许的目录里产生任何改动，未提交。")
    step(f"提交 {len(ok)} 个文件" + ("" if manual_push(ctx) else f"并推送到 origin/{branch}")
         + (f"（作者 {ctx.app.bot_login}）" if ctx.app else ""))
    git.write("add", "--", *ok)
    if manual_push(ctx):
        if ctx.app:
            git.write("-c", f"user.name={ctx.app.bot_login}", "-c", f"user.email={ctx.app.bot_email}",
                      "commit", "-m", message)
        else:
            git.write("commit", "-m", message)
        info(f"手动推送模式：已提交到本地分支 {branch}，暂不推送")
        return ok
    if ctx.app:
        ident = ["-c", f"user.name={ctx.app.bot_login}", "-c", f"user.email={ctx.app.bot_email}"]
        git.write(*ident, "commit", "-m", message)
        # 令牌只出现在本次命令行里，不写入 .git/config
        host = urllib.parse.urlparse(ctx.gh.repo()["url"]).netloc
        url = f"https://x-access-token:{ctx.sh.app_token}@{host}/{ctx.gh.repo()['full']}.git"
        git.write("push", url, f"{branch}:refs/heads/{branch}")
        git.write("fetch", "origin", branch, check=False)
        git.write("branch", f"--set-upstream-to=origin/{branch}", branch, check=False)
    else:
        git.write("commit", "-m", message)
        git.write("push", "-u", "origin", branch)
    return ok


def missing_doc_problems(ctx: Ctx, stage: str, read: Callable[[str], str | None], out_dir: str) -> list[str]:
    problems = [f"缺少必需文件 {out_dir}/{f}" for f in ctx.cfg.stages[stage]["required_files"]
                if read(f"{out_dir}/{f}") is None]
    if stage == "design":
        problems += [f"units.json：{e}" for e in validate_units(read(f"{out_dir}/units.json"), ctx.cfg.max_bolts())]
    return problems


# --- 文档阶段 ---------------------------------------------------------------

def doc_prompt(ctx: Ctx, issue: Issue, stage: str, revision: int, feedback: str, existing: list[str],
               prior: list[str]) -> str:
    cfg = ctx.cfg
    st = cfg.stages[stage]
    out_dir = cfg.stage_dir(issue.number, stage)
    values = {
        "intent_number": issue.number, "intent_title": issue.title, "intent_body": fence(issue.body),
        "stage": stage, "stage_title": cfg.status_title(st["ai_status"]), "aidlc_stages": st["aidlc_stages"],
        "output_dir": out_dir, "required_files": "、".join(f"`{f}`" for f in st["required_files"]),
        "revision": revision, "feedback": feedback, "max_bolts": cfg.max_bolts(),
        "role_tags": "、".join(f"`[{t['role_label']}]`" for t in cfg.teams.values()),
        "existing_artifacts": (("本阶段已有以下产物（这是修订：在其基础上修改，不要推倒重来；已回答的问题保留）：\n"
                                + file_list(existing)) if existing else "（无，本阶段首次生成。）"),
        "prior_artifacts": file_list(prior),
    }
    values["questions_format"] = render_template(load_prompt("_questions-format"), values)
    return render_template(load_prompt(stage), values)


def list_prior(ctx: Ctx, intent_no: int, stage: str, ref: str) -> list[str]:
    files: list[str] = []
    for s in PRIOR_STAGES[stage]:
        d = ctx.cfg.stage_dir(intent_no, s)
        found = ctx.git.ls_tree(ref, d) if not ctx.sh.offline else []
        if not found and (ROOT / d).is_dir():
            found = sorted(str(p.relative_to(ROOT)) for p in (ROOT / d).rglob("*") if p.is_file())
        files += found
    return files


def run_doc_stage(ctx: Ctx, issue: Issue, stage: str, agent: str) -> int:
    cfg, gh, git = ctx.cfg, ctx.gh, ctx.git
    st = cfg.stages[stage]
    n = issue.number
    revision = revision_of(ctx, issue)
    branch = cfg.artifact_branch(n, stage)
    out_dir = cfg.stage_dir(n, stage)
    base = gh.repo()["default_branch"]
    print(f"\nIntent #{n}「{issue.title}」→ 阶段 {stage}（{st['aidlc_stages']}），Revision #{revision}，AI：{agent}")

    changes, others, _ = collect_issue_feedback(issue, stage, revision)
    feedback = render_feedback(revision, changes, others)
    feedback += collect_answers(issue)

    if agent == "Copilot":
        return copilot_handoff(ctx, issue, stage, revision, feedback, branch, out_dir)

    orig_branch = guard_workspace(ctx)
    step(f"看板：{cfg.status_name(st['ai_status'])}（Waiting On = AI）")
    gh.set_status(issue, st["ai_status"])
    gh.set_field(issue, "ai_agent", agent)

    head_before = ""
    try:
        existed = prepare_branch(ctx, branch, base)
        base_ref = f"origin/{base}"
        prior = list_prior(ctx, n, stage, base_ref)
        if ctx.dry:
            existing = git.ls_tree(f"origin/{branch}", out_dir) if existed else []
        else:
            existing = sorted(str(p.relative_to(ROOT)) for p in (ROOT / out_dir).rglob("*") if p.is_file()) \
                if (ROOT / out_dir).is_dir() else []
        prompt = doc_prompt(ctx, issue, stage, revision, feedback, existing, prior)

        if ctx.dry:
            step("将发送给 Kiro 的 prompt：")
            print(prompt)
            plan("cd " + str(ROOT) + " && " + shlex.join(kiro_command("<上面的 prompt>", ctx.args.kiro_model)))
            preview_publish_doc(ctx, issue, stage, branch, out_dir)
            return 0

        head_before = git.head()
        step("AI 正在生成产物……")
        tail = run_kiro(prompt, ctx.args.timeout, ctx.args.kiro_model)

        read_wt = lambda p: (ROOT / p).read_text(encoding="utf-8") if (ROOT / p).is_file() else None
        problems = missing_doc_problems(ctx, stage, read_wt, out_dir)
        if problems:
            step("产物校验未通过，让 AI 修复一次：\n    " + "\n    ".join(problems))
            fix = (f"你刚才为 Intent #{n} 在 `{out_dir}/` 生成的产物有以下问题，请只在该目录内修复，"
                   f"不要运行 git：\n" + "\n".join(f"- {p}" for p in problems)
                   + "\n\n要求参照原任务（见 `tools/prompts/" + stage + ".md` 与 `aidlc/rules/aidlc-core.md`）。")
            tail = run_kiro(fix, ctx.args.timeout, ctx.args.kiro_model)
            problems = missing_doc_problems(ctx, stage, read_wt, out_dir)
            if problems:
                raise RunnerError("产物仍不完整，未推送：\n  " + "\n  ".join(problems)
                                  + "\n看板保持在 AI 状态；修复后可重新运行。")

        commit_and_push(ctx, branch, lambda f: f.startswith(out_dir + "/"),
                        f"aidlc(intent-{n}): {stage} 产物 (revision {revision}) [{agent}]", head_before)
        if manual_push(ctx):
            save_pending(ctx, n, {"kind": "doc", "stage": stage, "branch": branch, "out_dir": out_dir,
                                  "revision": revision, "agent": agent, "feedback": feedback,
                                  "summary": ai_summary(tail), "existed": existed})
            return 0
        pr = upsert_doc_pr(ctx, issue, stage, branch, out_dir, read_wt, revision, agent, feedback, ai_summary(tail), existed)
        publish_doc_gate(ctx, issue, stage, pr, branch, out_dir, read_wt, revision, agent)
    finally:
        if not ctx.dry and not ctx.sh.offline and orig_branch and orig_branch != "HEAD":
            if not git.dirty_files():
                git.write("checkout", orig_branch, check=False)
                info(f"已切回分支 {orig_branch}")
            else:
                warn(f"工作区仍有改动，停留在分支 {git.current_branch()}。")
    return 0


def doc_pr_body(ctx: Ctx, issue: Issue, stage: str, out_dir: str, read: Callable[[str], str | None], revision: int,
                agent: str, feedback: str, summary: str) -> str:
    cfg = ctx.cfg
    st = cfg.stages[stage]
    gate = cfg.gates[st["gate_status"]]
    qs = parse_questions(read(f"{out_dir}/questions.md") or "")
    unanswered = [q for q in qs if not q["answered"]]
    rows = []
    for f in st["required_files"] + (["questions.md"] if "questions.md" not in st["required_files"] else []):
        text = read(f"{out_dir}/{f}")
        if text is not None:
            rows.append(f"| `{f}` | {extract_summary(text) or '—'} |")
    roles = "、".join(cfg.role_label(t) for t in gate["required_teams"])
    lines = [
        cfg.marker("pr_marker_intent", number=issue.number),
        cfg.marker("pr_marker_stage", stage=stage),
        "",
        f"> 本 PR 由 AI（{agent}）生成，执行 AI-DLC 阶段：{st['aidlc_stages']}。",
        f"> **审批方式**：由 {roles} 在 Intent #{issue.number} 下评论 `/approve` 或 `/changes <原因>`（Gate 通过后自动合并本 PR）。",
        "",
        "## 产物",
        "| 文件 | 摘要 |", "|---|---|", *rows,
        "",
        f"## 澄清问题：共 {len(qs)} 个，待回答 {len(unanswered)} 个",
        "回答方式：直接在本 PR 中编辑 `questions.md` 的 `[Answer]:`，或在 Intent issue 下评论 `Q1: B`；然后评论 `/changes 已回答问题` 让 AI 修订。"
        if unanswered else "全部问题已回答。",
        "",
        f"## 修订信息（Revision #{revision}）",
        feedback,
    ]
    if summary:
        lines += ["", "## AI 运行总结", "```text", summary, "```"]
    lines += ["", "## 审核清单",
              "- [ ] 内容与 Intent 及上游产物一致，没有编造的事实或数字",
              "- [ ] `[假设]` 都已标注且可接受（或已在 questions.md 中提问）",
              "- [ ] 需求/故事/Unit 的 ID 稳定、可追溯",
              "", f"<sub>由 `tools/aidlc.py` 于 {now()} 生成</sub>"]
    return "\n".join(lines)


def upsert_doc_pr(ctx: Ctx, issue: Issue, stage: str, branch: str, out_dir: str, read: Callable[[str], str | None],
                  revision: int, agent: str, feedback: str, summary: str, existed: bool) -> dict:
    gh, cfg = ctx.gh, ctx.cfg
    title = f"[Intent #{issue.number}] {cfg.status_title(cfg.stages[stage]['ai_status'])}产物（{stage}）"
    body = doc_pr_body(ctx, issue, stage, out_dir, read, revision, agent, feedback, summary)
    labels = ["aidlc:artifact", "ai-generated"]
    pr = gh.find_pr(branch)
    if pr:
        step(f"更新已有 PR #{pr['number']}")
        gh.update_pr(pr, title, body, labels)
    else:
        step("创建产物 PR")
        pr = gh.create_pr(branch, gh.repo()["default_branch"], title, body, labels, draft=False)
    info(f"PR：{pr['url']}")
    return pr


def publish_doc_gate(ctx: Ctx, issue: Issue, stage: str, pr: dict, branch: str, out_dir: str,
                     read: Callable[[str], str | None], revision: int, agent: str) -> None:
    """把 Intent 推进到 Gate：Status/Waiting On/Approver/Artifact + needs-answers 标签 + 摘要评论。"""
    cfg, gh = ctx.cfg, ctx.gh
    st = cfg.stages[stage]
    gate_key = st["gate_status"]
    qs = parse_questions(read(f"{out_dir}/questions.md") or "")
    unanswered = [q for q in qs if not q["answered"]]
    artifact_url = f"{gh.repo()['url']}/tree/{branch}/{out_dir}"

    step(f"看板：{cfg.status_name(gate_key)}" + ("（有未回答问题 → Waiting On = Answers）" if unanswered else ""))
    gh.set_status(issue, gate_key, waiting_on="Answers" if unanswered else None)
    gh.set_field(issue, "artifact", artifact_url)
    if unanswered:
        gh.edit_issue_labels(issue.number, add=["needs-answers"])
    elif "needs-answers" in issue.labels:
        gh.edit_issue_labels(issue.number, remove=["needs-answers"])

    gate = cfg.gates[gate_key]
    roles = "、".join(f"**{cfg.role_label(t)}**（team `{cfg.teams[t]['slug']}`）" for t in gate["required_teams"])
    summary_lines = []
    for f in st["required_files"]:
        s = extract_summary(read(f"{out_dir}/{f}"))
        if s and f != "questions.md":
            summary_lines.append(f"- **{f}**：{s}")
    q_lines = []
    for q in unanswered:
        q_lines.append(f"- **Q{q['no']}. {q['title']}**")
        if q["options"]:
            q_lines.append("  " + " / ".join(q["options"]))
    body = [
        RUNNER_MARK.format(stage=stage),
        f"### AI 已完成「{cfg.status_title(st['ai_status'])}」（Revision #{revision}，{agent}）",
        "",
        f"- 产物 PR：{pr['url']}",
        f"- 产物目录：{artifact_url}",
        f"- AI-DLC 阶段：{st['aidlc_stages']}",
    ]
    if summary_lines:
        body += ["", "#### 摘要", *summary_lines]
    if unanswered:
        body += ["", f"#### 待回答问题（{len(unanswered)} 个）",
                 "> 回答方式：在 PR 中编辑 `questions.md` 的 `[Answer]:`，或直接在本 issue 评论（如 `Q1: B`）。"
                 "回答后评论 `/changes 已回答问题`，AI 会据此修订产物。", *q_lines]
    body += ["", "#### 下一步",
             f"- 审批人：{roles}",
             "- 可用指令：" + "  ".join(f"`{c}`" for c in gate_commands(ctx, gate_key, revision)),
             "", f"<sub>由 `tools/aidlc.py` 于 {now()} 生成</sub>"]
    step(f"在 Intent #{issue.number} 上评论摘要")
    gh.comment(issue.number, "\n".join(body))
    print(f"\n完成：Intent #{issue.number} 已进入「{cfg.status_name(gate_key)}」，等待 "
          f"{'、'.join(cfg.role_label(t) for t in gate['required_teams'])} 审批。PR：{pr['url']}")


def preview_publish_doc(ctx: Ctx, issue: Issue, stage: str, branch: str, out_dir: str) -> None:
    cfg = ctx.cfg
    st = cfg.stages[stage]
    step("AI 完成后计划执行的操作：")
    plan(f"校验必需文件：{', '.join(st['required_files'])}" + ("，并校验 units.json schema" if stage == "design" else ""))
    plan(f"git add {out_dir}/ && git commit -m 'aidlc(intent-{issue.number}): {stage} 产物 …' && git push -u origin {branch}")
    plan(f"gh pr create/edit --head {branch} --label aidlc:artifact --label ai-generated  "
         f"(body 含 '{cfg.marker('pr_marker_intent', number=issue.number)}' 与 '{cfg.marker('pr_marker_stage', stage=stage)}')")
    plan(f"看板 Status={cfg.status_name(st['gate_status'])}，Waiting On=Human（questions.md 有未答问题时=Answers 并加 needs-answers），"
         f"Approver Role={cfg.option_name('approver_role', cfg.statuses[st['gate_status']]['approver'])}，"
         f"Artifact={ctx.gh.repo()['url']}/tree/{branch}/{out_dir}")
    plan(f"gh issue comment {issue.number}  # 摘要 + 待回答问题 + PR 链接 + 审批指令")


# --- Copilot ---------------------------------------------------------------

def copilot_handoff(ctx: Ctx, issue: Issue, stage: str, revision: int, feedback: str, branch: str,
                    out_dir: str | None) -> int:
    """企业 GHEC 环境：不调 Kiro，在 issue 上贴说明并指派给 Copilot coding agent。"""
    cfg, gh = ctx.cfg, ctx.gh
    n = issue.number
    st = cfg.stages[stage]
    if stage == "code":
        intent_no = parent_intent(issue)
        prompt = code_prompt(ctx, issue, intent_no, revision, feedback,
                             list_prior(ctx, intent_no, "code", f"origin/{gh.repo()['default_branch']}") if intent_no else [])
        deliver = [cfg.marker("pr_marker_unit", number=n), f"Closes #{n}"]
        scope = "只修改 `app/`、`tests/`（必要时 `requirements.txt`）"
        after = "Copilot 开 PR 后，`code-pr.yml` 会自动把 Unit 推进到「代码评审」。"
    else:
        prior = list_prior(ctx, n, stage, f"origin/{gh.repo()['default_branch']}")
        prompt = doc_prompt(ctx, issue, stage, revision, feedback, [], prior)
        deliver = [cfg.marker("pr_marker_intent", number=n), cfg.marker("pr_marker_stage", stage=stage)]
        scope = f"只修改 `{out_dir}/`"
        after = f"Copilot 开 PR 后，开发者在 IDE 中对 AI 说「Copilot 的 PR 好了，继续 #{n}」（`aidlc-board` skill；也可直接运行 `python3 tools/aidlc.py finalize {n}`），把 Intent 推进到 Gate。"
    body = "\n".join([
        RUNNER_MARK.format(stage=stage) if stage != "code" else "<!-- aidlc-runner stage=code -->",
        f"### @copilot 请执行 AI-DLC 阶段：{st['aidlc_stages']}",
        "",
        "交付要求：",
        f"- {scope}，遵守仓库根目录 `AGENTS.md` / `.github/copilot-instructions.md`。",
        f"- 建议分支名 `{branch}`；向 `{gh.repo()['default_branch']}` 开 PR，**PR 描述中必须原样包含以下行**：",
        "  ```", *[f"  {d}" for d in deliver], "  ```",
        f"- PR 加标签 `{'aidlc:code' if stage == 'code' else 'aidlc:artifact'}`、`ai-generated`（若无权限可省略，由 runner/Actions 补上）。",
        "",
        "<details><summary>完整任务说明（AI-DLC stage prompt）</summary>",
        "",
        prompt,
        "",
        "</details>",
        "",
        f"<sub>{after}</sub>",
    ])
    step(f"看板：{cfg.status_name(st['ai_status'])}（AI Agent = Copilot）")
    gh.set_status(issue, st["ai_status"])
    gh.set_field(issue, "ai_agent", "Copilot")
    step(f"在 #{n} 上发布 Copilot 任务说明并指派给 @copilot")
    if ctx.dry:
        print(body)
    gh.comment(n, body)
    gh.assign_copilot(n)
    print(f"\n已交给 GitHub Copilot coding agent。{after}")
    return 0


# --- finalize（Copilot 产物 PR → Gate） --------------------------------------

def finalize(ctx: Ctx, issue: Issue) -> int:
    cfg, gh, git = ctx.cfg, ctx.gh, ctx.git
    if issue.kind != "intent":
        raise RunnerError("finalize 只用于 Intent 的文档阶段；代码 PR 由 code-pr.yml 自动处理。")
    status = current_status(ctx, issue)
    stage = ctx.args.stage or DOC_STAGE_BY_STATUS.get(status or "")
    if stage not in ("ideation", "requirements", "design"):
        raise RunnerError(f"无法从当前状态 {status} 推断阶段，请用 --stage 指定。")
    n = issue.number
    branch = cfg.artifact_branch(n, stage)
    out_dir = cfg.stage_dir(n, stage)
    if ctx.args.pr:
        pr = gh.pr_by_number(ctx.args.pr)
    else:
        pr = gh.find_pr(branch)
        if not pr:
            m_i, m_s = cfg.marker("pr_marker_intent", number=n), cfg.marker("pr_marker_stage", stage=stage)
            cands = [p for p in gh.search_prs(m_i) if m_i in (p.get("body") or "") and m_s in (p.get("body") or "")]
            pr = cands[0] if cands else None
    if not pr:
        raise RunnerError(f"没找到 Intent #{n} 阶段 {stage} 的 open PR，可用 --pr <编号> 指定。")
    head = pr.get("headRefName") or branch
    step(f"读取 PR #{pr['number']}（分支 {head}）的产物")
    if ctx.sh.offline:
        read = lambda p: None
    else:
        git.sh.run(["git", "fetch", "origin", head])
        read = lambda p: git.show("FETCH_HEAD", p)
    problems = missing_doc_problems(ctx, stage, read, out_dir)
    if problems and not ctx.dry:
        raise RunnerError("产物不完整，请让 AI 修复后再 finalize：\n  " + "\n  ".join(problems))
    body = pr.get("body") or ""
    revision = revision_of(ctx, issue)
    markers = [cfg.marker("pr_marker_intent", number=n), cfg.marker("pr_marker_stage", stage=stage)]
    missing = [m for m in markers if m not in body]
    gh.update_pr(pr, None, ("\n".join(missing) + "\n\n" + body) if missing else body, ["aidlc:artifact", "ai-generated"])
    if head != branch:
        warn(f"PR 分支是 {head}（不是 {branch}）。gate-command.yml 需要按 PR 标记查找 PR，否则 /approve 时会找不到。")
    publish_doc_gate(ctx, issue, stage, pr, head, out_dir, read, revision, agent_name(ctx))
    return 0


# --- 代码阶段 ---------------------------------------------------------------

def parent_intent(issue: Issue) -> int | None:
    if issue.parent_number:
        return issue.parent_number
    m = re.search(r"AIDLC-Intent:\s*#(\d+)", issue.body)
    return int(m.group(1)) if m else None


def code_prompt(ctx: Ctx, issue: Issue, intent_no: int | None, revision: int, feedback: str, prior: list[str]) -> str:
    st = ctx.cfg.stages["code"]
    values = {"unit_number": issue.number, "unit_title": issue.title, "unit_body": fence(issue.body),
              "intent_number": intent_no or "?", "aidlc_stages": st["aidlc_stages"], "revision": revision,
              "feedback": feedback, "prior_artifacts": file_list(prior)}
    return render_template(load_prompt("code"), values)


def python_for_tests() -> str:
    if os.environ.get("AIDLC_PYTHON"):
        return os.environ["AIDLC_PYTHON"]
    venv = ROOT / ".venv" / "bin" / "python"
    return str(venv) if venv.exists() else sys.executable


def run_pytest() -> tuple[bool, str]:
    py = python_for_tests()
    step(f"运行测试：{py} -m pytest -q")
    try:
        # py = 仓库 .venv 中的解释器或 AIDLC_PYTHON 指定的解释器；列表形式执行，不经过 shell
        p = subprocess.run([py, "-m", "pytest", "-q"], cwd=ROOT, capture_output=True, text=True, timeout=900)  # nosec B603
    except subprocess.TimeoutExpired:
        return False, "pytest 超时（15 分钟）"
    out = (p.stdout + p.stderr).strip()
    # 测试输出会进入 PR 描述：去掉本机绝对路径（仓库根目录、用户主目录），避免泄露本机用户名与目录结构
    out = out.replace(str(ROOT) + os.sep, "").replace(str(ROOT), ".").replace(str(Path.home()), "~")
    tail = "\n".join(out.splitlines()[-60:])
    print(tail)
    if p.returncode == 0:
        return True, tail
    if "No module named pytest" in out:
        return False, "当前 Python 环境没有安装 pytest（可设置 AIDLC_PYTHON 或在仓库根目录建 .venv）。\n" + tail
    return False, tail


def run_code_stage(ctx: Ctx, issue: Issue, agent: str) -> int:
    cfg, gh, git = ctx.cfg, ctx.gh, ctx.git
    n = issue.number
    st = cfg.stages["code"]
    revision = revision_of(ctx, issue)
    branch = cfg.code_branch(n)
    base = gh.repo()["default_branch"]
    intent_no = parent_intent(issue)
    print(f"\nUnit #{n}「{issue.title}」→ 阶段 code（{st['aidlc_stages']}），Revision #{revision}，AI：{agent}"
          + (f"，所属 Intent #{intent_no}" if intent_no else "，未找到所属 Intent"))

    pr = gh.find_pr(branch)
    changes, others, since = collect_issue_feedback(issue, "code", revision)
    review = gh.pr_review_feedback(pr["number"], since) if pr else []
    feedback = render_feedback(revision, changes, others, review, code=True)
    feedback += collect_answers(issue)

    if agent == "Copilot":
        return copilot_handoff(ctx, issue, "code", revision, feedback, branch, None)

    orig_branch = guard_workspace(ctx)
    step(f"看板：{cfg.status_name(st['ai_status'])}（Waiting On = AI）")
    gh.set_status(issue, st["ai_status"])
    gh.set_field(issue, "ai_agent", agent)
    try:
        existed = prepare_branch(ctx, branch, base)
        prior = list_prior(ctx, intent_no, "code", f"origin/{base}") if intent_no else []
        if not prior:
            prior = sorted(str(p.relative_to(ROOT)) for p in (ROOT / cfg.conv["docs_root"]).rglob("*")
                           if p.is_file() and "/inception/" in str(p)) if (ROOT / cfg.conv["docs_root"]).is_dir() else []
        prompt = code_prompt(ctx, issue, intent_no, revision, feedback, prior)
        if ctx.dry:
            step("将发送给 Kiro 的 prompt：")
            print(prompt)
            plan("cd " + str(ROOT) + " && " + shlex.join(kiro_command("<上面的 prompt>", ctx.args.kiro_model)))
            step("AI 完成后计划执行的操作：")
            plan(f"{python_for_tests()} -m pytest -q   # 失败时 PR 设为 draft 并在 body 报告")
            plan(f"git add app/ tests/ [requirements.txt] && git commit && git push -u origin {branch}")
            plan(f"gh pr create/edit --head {branch} --label aidlc:code --label ai-generated  "
                 f"(body 含 '{cfg.marker('pr_marker_unit', number=n)}' 与 'Closes #{n}')")
            plan(f"看板 Status={cfg.status_name(st['gate_status'])}（测试失败时保持 {cfg.status_name(st['ai_status'])}、"
                 f"Waiting On=Human），Artifact=<PR URL>；gh issue comment {n}")
            return 0

        head_before = git.head()
        step("AI 正在生成代码与测试……")
        tail = run_kiro(prompt, ctx.args.timeout, ctx.args.kiro_model)
        passed, test_out = run_pytest()
        files = commit_and_push(ctx, branch, lambda f: f.startswith(ALLOWED_CODE_PATHS),
                                f"aidlc(unit-{n}): {issue.title} (revision {revision}) [{agent}]", head_before)
        d = {"kind": "code", "branch": branch, "base": base, "intent_no": intent_no, "revision": revision,
             "agent": agent, "feedback": feedback, "summary": ai_summary(tail), "passed": passed,
             "test_out": test_out[-6000:], "files": files}
        if manual_push(ctx):
            save_pending(ctx, n, d)
            return 0
        publish_code_pr(ctx, issue, d, pr)
    finally:
        if not ctx.dry and orig_branch and orig_branch != "HEAD":
            if not git.dirty_files():
                git.write("checkout", orig_branch, check=False)
                info(f"已切回分支 {orig_branch}")
            else:
                warn(f"工作区仍有改动，停留在分支 {git.current_branch()}。")
    return 0


def publish_code_pr(ctx: Ctx, issue: Issue, d: dict, pr: dict | None) -> None:
    """代码 PR：创建/更新 PR、推进 Unit 看板状态、评论。push 之后执行（自动或手动推送均可）。"""
    cfg, gh = ctx.cfg, ctx.gh
    n = issue.number
    st = cfg.stages["code"]
    branch, base, intent_no, revision, agent = d["branch"], d["base"], d["intent_no"], d["revision"], d["agent"]
    feedback, passed, test_out, files, summary = d["feedback"], d["passed"], d["test_out"], d["files"], d["summary"]

    body = "\n".join([
        cfg.marker("pr_marker_unit", number=n),
        f"Closes #{n}",
        *( [cfg.marker("pr_marker_intent", number=intent_no)] if intent_no else []),
        "",
        f"> 本 PR 由 AI（{agent}）生成，执行 AI-DLC 阶段：{st['aidlc_stages']}。请开发负责人 Review。",
        "",
        "## 测试结果",
        f"`pytest -q`：{'通过' if passed else '**失败**（PR 保持 draft，请查看下方输出）'}",
        "```text", test_out[-6000:], "```",
        "",
        "## 改动文件", file_list(files),
        "",
        f"## 修订信息（Revision #{revision}）", feedback,
        *( ["", "## AI 运行总结", "```text", summary, "```"] if summary else []),
        "",
        "## 审核清单",
        "- [ ] 只实现了本 Unit 的范围，符合设计文档与 ADR",
        "- [ ] 每条验收标准（AC）都有测试",
        "- [ ] 无硬编码密钥 / 敏感信息",
        "", f"<sub>由 `tools/aidlc.py` 于 {now()} 生成</sub>",
    ])
    labels = ["aidlc:code", "ai-generated"]
    title = f"{issue.title}（Unit #{n}）"
    if pr:
        step(f"更新已有代码 PR #{pr['number']}")
        gh.update_pr(pr, title, body, labels)
        gh.set_pr_draft(pr, draft=not passed)
    else:
        step("创建代码 PR" + ("（draft，测试未通过）" if not passed else ""))
        pr = gh.create_pr(branch, base, title, body, labels, draft=not passed)
    info(f"PR：{pr['url']}")

    if passed:
        step(f"看板：{cfg.status_name(st['gate_status'])}（等待开发负责人 Review）")
        gh.set_status(issue, st["gate_status"])
    else:
        step("看板：测试未通过，保持 AI 构建状态，Waiting On = Human（需要开发者介入）")
        gh.set_field(issue, "waiting_on", "Human")
    gh.set_field(issue, "artifact", pr["url"])
    gh.comment(n, "\n".join([
        "<!-- aidlc-runner stage=code -->",
        f"### AI 已完成 Unit 代码生成（Revision #{revision}，{agent}）",
        f"- 代码 PR：{pr['url']}",
        f"- 测试：{'pytest 全部通过' if passed else 'pytest **失败**，PR 为 draft，需要开发者介入'}",
        f"- 改动 {len(files)} 个文件",
        "",
        "**下一步**：开发负责人在 PR 上 Review（Approve 后合并；Request changes 后，开发者在 IDE 中对 AI 说"
        f"「按 Review 意见修订 Unit #{n}」，由 `aidlc-board` skill 修订）。",
    ]))
    print(f"\n完成：Unit #{n} 代码 PR {pr['url']}（测试{'通过' if passed else '失败'}）")


# ---------------------------------------------------------------------------
# 命令
# ---------------------------------------------------------------------------

def now() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def make_ctx(args: argparse.Namespace) -> Ctx:
    if getattr(args, "offline", False):
        args.dry_run = True
    cfg = Config.load(args.config)
    sh = Shell(dry_run=getattr(args, "dry_run", False), offline=getattr(args, "offline", False))
    if sh.offline:
        gh: GitHub = FakeGitHub(sh, cfg, args.fake_kind, args.fake_status or ("build_ai" if args.fake_kind == "unit" else "intake"))
        if (args.fake_status or "intake") not in cfg.statuses:
            raise RunnerError(f"--fake-status 未知：{args.fake_status}")
    else:
        if not shutil.which("gh"):
            raise RunnerError("找不到 gh（GitHub CLI），请先安装并 gh auth login。")
        gh = GitHub(sh, cfg)
    if sh.dry_run:
        print("[dry-run] 只打印 prompt 与计划执行的写操作，不调用 AI、不修改 GitHub/git。"
              + ("（offline：使用假 issue，不访问网络）" if sh.offline else ""))
    ctx = Ctx(cfg=cfg, sh=sh, gh=gh, git=Git(sh), args=args)
    if args.command != "status":
        setup_identity(ctx)
    return ctx


def setup_identity(ctx: Ctx) -> None:
    """AI 产出（commit / PR / 评论 / 看板更新）用 GitHub App（aidlc-bot）身份，人只负责审批。"""
    if ctx.sh.offline:
        plan("AI 身份：offline 模式不获取 GitHub App 令牌")
        return
    repo_url = ctx.gh.repo()["url"]
    host = urllib.parse.urlparse(repo_url).netloc
    app = AppAuth("https://api.github.com" if host == "github.com" else f"https://{host}/api/v3")
    if not app.configured:
        warn("未设置 AIDLC_APP_ID / AIDLC_APP_KEY_FILE：将使用你本人的 gh 令牌和 git 身份。"
             "这样 PR 作者会是你本人，而 GitHub 不允许作者批准自己的 PR —— AI-DLC 的"
             "「AI 产出、人审批」职责分离会失效。配置方法见 tools/.env.example。")
        return
    if ctx.dry:
        plan(f"AI 身份：将用 GitHub App（AIDLC_APP_ID={app.app_id}）换取安装令牌，以 <app-slug>[bot] 身份提交、开 PR、评论、更新看板")
        return
    step("获取 GitHub App 安装令牌（AI 身份）")
    owner = ctx.gh.repo()["full"].split("/")[0]
    token = app.mint(owner)
    ctx.sh.app_token = token
    ctx.sh.secrets.append(token)
    ctx.app = app
    info(f"AI 身份：{app.bot_login}（commit 作者 {app.bot_email}）")


def pending_hint(n: int) -> str | None:
    """本地有“已提交、等待 push/publish”的记录时返回提示（手动推送模式的中间状态）。"""
    path = pending_path(n)
    if not path.exists():
        return None
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    branch = d.get("branch", "?")
    return (f"#{n} 已在本地生成并提交（分支 {branch}），正在等待推送和发布：\n"
            f"  1. 如尚未推送：git push -u origin {branch}\n"
            f"  2. 推送后：python3 tools/aidlc.py publish {n}")


def cmd_run(args: argparse.Namespace) -> int:
    hint = pending_hint(args.number)
    if hint and not getattr(args, "dry_run", False):
        raise RunnerError(hint + "\n不要重新运行 run，以免重复生成。")
    ctx = make_ctx(args)
    step(f"读取 issue #{args.number} 与看板状态")
    issue = ctx.gh.issue(args.number)
    status = current_status(ctx, issue)
    agent = agent_name(ctx)
    info(f"类型：{issue.kind}　状态：{issue.values.get('Status') or '（不在看板上）'}　"
         f"Revision：{revision_of(ctx, issue)}　AI：{agent}")
    if issue.kind == "intent":
        if status is None:
            warn("Intent 不在看板上或没有 Status，按「意图池」处理。")
            status = "intake"
        stage = DOC_STAGE_BY_STATUS.get(status)
        if not stage:
            explain_waiting(ctx, issue, status)
            return 0
        return run_doc_stage(ctx, issue, stage, agent)
    if issue.kind == "unit":
        if status != "build_ai":
            explain_waiting(ctx, issue, status)
            return 0
        return run_code_stage(ctx, issue, agent)
    raise RunnerError(f"issue #{issue.number} 没有 aidlc:intent / aidlc:unit 标签，runner 不处理（标签：{issue.labels}）。")


def cmd_publish(args: argparse.Namespace) -> int:
    """手动推送之后：确认远端分支已是本地提交，然后开/更新 PR、推进看板、评论。"""
    ctx = make_ctx(args)
    n = args.number
    path = pending_path(n)
    if not path.exists():
        raise RunnerError(f"没有找到 #{n} 的待发布记录（{path.name}）。请先运行 `python3 tools/aidlc.py run {n}`。")
    d = json.loads(path.read_text(encoding="utf-8"))
    branch = d["branch"]
    remote = ctx.git.out("ls-remote", "--heads", "origin", branch, check=False).split()
    if not remote or remote[0] != d["sha"]:
        raise RunnerError(f"远端分支 origin/{branch} 还不是本地提交 {d['sha'][:8]}，请先执行：\n  git push -u origin {branch}")
    ctx.git.write("fetch", "origin", branch, check=False)
    issue = ctx.gh.issue(n)
    step(f"已确认推送：origin/{branch} @ {d['sha'][:8]}，继续发布")
    if d["kind"] == "doc":
        read = lambda p: ctx.git.show(f"origin/{branch}", p)
        pr = upsert_doc_pr(ctx, issue, d["stage"], branch, d["out_dir"], read, d["revision"], d["agent"],
                           d["feedback"], d["summary"], d["existed"])
        publish_doc_gate(ctx, issue, d["stage"], pr, branch, d["out_dir"], read, d["revision"], d["agent"])
    else:
        publish_code_pr(ctx, issue, d, ctx.gh.find_pr(branch))
    if not ctx.dry:
        path.unlink()
    return 0


def cmd_finalize(args: argparse.Namespace) -> int:
    ctx = make_ctx(args)
    issue = ctx.gh.issue(args.number)
    return finalize(ctx, issue)


def cmd_status(args: argparse.Namespace) -> int:
    ctx = make_ctx(args)
    issue = ctx.gh.issue(args.number)
    cfg = ctx.cfg
    print(f"#{issue.number} {issue.title}\n  {issue.url}\n  类型：{issue.kind}　标签：{', '.join(issue.labels) or '—'}")
    if issue.parent_number:
        print(f"  父 issue：#{issue.parent_number}")
    if not issue.item_id:
        print("  不在看板（Project）里。")
        return 0
    order = ["Status"] + [f["name"] for f in cfg.data["fields"]]
    for name in order + [k for k in issue.values if k not in order]:
        if name in issue.values or name in order:
            v = issue.values.get(name)
            if name == cfg.field_name("waiting_on") or name == cfg.field_name("approver_role"):
                key = "waiting_on" if name == cfg.field_name("waiting_on") else "approver_role"
                v = f"{v}（{cfg.option_value(key, v)}）" if v else v
            print(f"  {name:<16} {v if v not in (None, '') else '—'}")
    status = current_status(ctx, issue)
    hint = pending_hint(issue.number)
    if hint:
        print("\n下一步（待发布）：" + hint)
        return 0
    if issue.kind == "intent" and status in DOC_STAGE_BY_STATUS:
        print(f"\n下一步：python tools/aidlc.py run {issue.number}   # AI 执行 {DOC_STAGE_BY_STATUS[status]} 阶段")
    elif issue.kind == "unit" and status == "build_ai":
        print(f"\n下一步：python tools/aidlc.py run {issue.number}   # AI 生成代码")
    else:
        explain_waiting(ctx, issue, status)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aidlc.py",
        description="AI-DLC 本地 AI runner：按看板状态让 AI（Kiro / Copilot）执行当前阶段，并更新 PR 与看板。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=("示例：\n"
                "  python tools/aidlc.py run 1                 # Intent #1：立项分析 / 需求 / 设计（按当前状态）\n"
                "  python tools/aidlc.py run 7                 # Unit #7：生成代码 + 测试 + PR\n"
                "  python tools/aidlc.py run 1 --dry-run       # 只看 prompt 和计划操作\n"
                "  python tools/aidlc.py run 1 --dry-run --offline --fake-status req_ai\n"
                "  python tools/aidlc.py run 1 --agent copilot # 指派给 GitHub Copilot（企业 GHEC 环境）\n"
                "  python tools/aidlc.py finalize 1            # Copilot 产物 PR 就绪后推进到 Gate\n"
                "  python tools/aidlc.py run 1 --manual-push   # 只 commit，人工 git push 后再 publish\n"
                "  python tools/aidlc.py publish 1             # 手动推送完成后继续\n"
                "  python tools/aidlc.py status 1"))
    p.add_argument("--config", help="aidlc.config.json 路径（默认 .github/aidlc/aidlc.config.json）")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("number", type=int, help="issue 编号（Intent 或 Unit）")
        sp.add_argument("--dry-run", action="store_true", help="只打印 prompt 和计划执行的操作，不做任何修改")
        sp.add_argument("--offline", action="store_true", help="不访问 GitHub，用假 issue 演练（隐含 --dry-run）")
        sp.add_argument("--fake-kind", choices=["intent", "unit"], default="intent", help="offline 假 issue 类型")
        sp.add_argument("--fake-status", help="offline 假 issue 的 Status key（如 intake / req_ai / design_ai / build_ai）")
        sp.add_argument("--agent", type=str.lower, choices=["kiro", "copilot"],
                        help="AI 执行者（默认取 repo variable AIDLC_AI_AGENT，否则 kiro）")

    r = sub.add_parser("run", help="执行 issue 当前状态对应的 AI 阶段")
    common(r)
    r.add_argument("--timeout", type=int, default=30, help="Kiro 单次运行超时（分钟，默认 30）")
    r.add_argument("--kiro-model", default=os.environ.get("AIDLC_KIRO_MODEL"), help="传给 kiro-cli --model")
    r.add_argument("--manual-push", action="store_true",
                   help="只 commit 不 push，由人执行 git push 后再运行 publish（也可设 AIDLC_PUSH_MODE=manual）")
    r.set_defaults(func=cmd_run)

    pb = sub.add_parser("publish", help="（手动推送模式）git push 之后：开/更新 PR、推进看板、评论")
    common(pb)
    pb.set_defaults(func=cmd_publish)

    f = sub.add_parser("finalize", help="（Copilot 路径）为已打开的产物 PR 补标记/标签，并把 Intent 推进到 Gate")
    common(f)
    f.add_argument("--stage", choices=["ideation", "requirements", "design"], help="阶段（默认按当前状态推断）")
    f.add_argument("--pr", type=int, help="产物 PR 编号（默认按分支名或 PR 标记查找）")
    f.set_defaults(func=cmd_finalize)

    s = sub.add_parser("status", help="查看 issue 在看板上的字段")
    common(s)
    s.set_defaults(func=cmd_status)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except RunnerError as e:
        print(f"\n[错误] {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
