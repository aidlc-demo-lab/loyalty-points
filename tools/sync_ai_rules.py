#!/usr/bin/env python3
"""把 AI 规则单一来源 aidlc/rules/aidlc-core.md 生成为各 AI 工具的规则文件。

生成：
  .kiro/steering/aidlc.md          Kiro steering（front-matter: inclusion: always）
  AGENTS.md                        通用 AI agent 约定（Copilot CLI / coding agent 等会读取）
  .github/copilot-instructions.md  GitHub Copilot 仓库级指令
  .kiro/skills/<name>/SKILL.md     Kiro（IDE 与 CLI）读取的 Agent Skills
  .agents/skills/<name>/SKILL.md   GitHub Copilot 与 Kiro CLI 读取的 Agent Skills
                                   （skill 源文件：aidlc/skills/<name>/SKILL.md）

用法：
  python tools/sync_ai_rules.py          # 生成/覆盖
  python tools/sync_ai_rules.py --check  # 只检查是否最新（CI 用），不一致时退出码 1
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "aidlc" / "rules" / "aidlc-core.md"
SKILLS_SOURCE = ROOT / "aidlc" / "skills"
SKILL_TARGETS = (ROOT / ".kiro" / "skills", ROOT / ".agents" / "skills")
SKILL_BANNER = (
    "<!-- 本文件由 tools/sync_ai_rules.py 从 aidlc/skills/{name}/SKILL.md 生成，请勿直接修改。 -->\n"
)

BANNER = (
    "<!-- 本文件由 tools/sync_ai_rules.py 从 aidlc/rules/aidlc-core.md 生成，请勿直接修改。"
    "修改规则请编辑源文件后重新运行脚本。 -->\n\n"
)

UPSTREAM_NOTE = (
    "\n\n---\n\n"
    "上游 AI-DLC 规则原文（awslabs/aidlc-workflows v2.11.5，MIT-0）见 `aidlc/upstream/v2.11.5/`，"
    "需要细节时可查阅其中的 stage 定义文件；如与本文件冲突，以本文件为准。\n"
)


def render(source_text: str) -> dict[Path, str]:
    body = source_text.rstrip() + UPSTREAM_NOTE
    return {
        ROOT / ".kiro" / "steering" / "aidlc.md": "---\ninclusion: always\n---\n\n" + BANNER + body,
        ROOT / "AGENTS.md": BANNER + body,
        ROOT / ".github" / "copilot-instructions.md": BANNER + body,
    }


def render_skills() -> dict[Path, str]:
    """Agent Skills：front-matter 必须在文件开头，生成标记放在 front-matter 之后。"""
    outputs: dict[Path, str] = {}
    if not SKILLS_SOURCE.is_dir():
        return outputs
    for src in sorted(SKILLS_SOURCE.glob("*/SKILL.md")):
        name = src.parent.name
        text = src.read_text(encoding="utf-8")
        if not text.startswith("---\n"):
            raise SystemExit(f"[错误] {src} 缺少 front-matter")
        end = text.index("\n---\n", 4) + 5
        rendered = text[:end] + SKILL_BANNER.format(name=name) + text[end:]
        for target in SKILL_TARGETS:
            outputs[target / name / "SKILL.md"] = rendered
    return outputs


def main() -> int:
    parser = argparse.ArgumentParser(description="同步 AI 规则文件")
    parser.add_argument("--check", action="store_true", help="只检查生成文件是否最新")
    args = parser.parse_args()

    if not SOURCE.exists():
        print(f"[错误] 找不到规则源文件：{SOURCE}", file=sys.stderr)
        return 2

    outputs = render(SOURCE.read_text(encoding="utf-8"))
    outputs.update(render_skills())
    stale = []
    for path, content in outputs.items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == content:
            print(f"[最新] {path.relative_to(ROOT)}")
            continue
        if args.check:
            stale.append(path)
            print(f"[过期] {path.relative_to(ROOT)}")
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        print(f"[已生成] {path.relative_to(ROOT)}")

    if stale:
        print("规则文件与源文件不一致，请运行：python tools/sync_ai_rules.py", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
