#!/usr/bin/env python3
"""PreToolUse hook: let each agent edit only the repo paths it owns.

Claude Code passes the tool call as JSON on stdin. Inside a subagent the JSON carries `agent_type`;
in the main session it does not, and the main session is treated as the lead.

Exit 0 = allow. Exit 2 = block, and stderr is shown to the agent as the reason.

Limits: this guards the file-editing tools. A shell command could still write a file; CODEOWNERS,
branch protection and scripts/check_boundaries.py catch that on GitHub.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
RULES_FILE = Path(__file__).with_name("path_rules.json")


def load_rules() -> dict[str, list[str]]:
    rules = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    return {k: v for k, v in rules.items() if not k.startswith("_")}


def repo_relative(file_path: str, project_dir: Path) -> str | None:
    """Return the path relative to the repo root, or None if it is outside the repo."""
    p = Path(file_path)
    if not p.is_absolute():
        p = project_dir / p
    try:
        rel = p.resolve().relative_to(project_dir.resolve())
    except ValueError:
        return None
    return rel.as_posix()


def allowed(rel: str, prefixes: list[str]) -> bool:
    for prefix in prefixes:
        if prefix.endswith("/"):
            if rel == prefix.rstrip("/") or rel.startswith(prefix):
                return True
        elif rel == prefix:
            return True
    return False


def decide(event: dict, project_dir: Path, rules: dict[str, list[str]]) -> tuple[bool, str]:
    if event.get("tool_name") not in EDIT_TOOLS:
        return True, ""
    tool_input = event.get("tool_input") or {}
    file_path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not file_path:
        return True, ""
    rel = repo_relative(file_path, project_dir)
    if rel is None:
        return True, ""  # scratch files outside the repo are fine
    agent = event.get("agent_type") or "lead"
    if agent not in rules:
        return False, (
            f"Agent '{agent}' has no write access in this repo. "
            "Delegate to the owning agent named in CLAUDE.md."
        )
    if allowed(rel, rules[agent]):
        return True, ""
    owners = [name for name, prefixes in rules.items() if allowed(rel, prefixes)]
    owner = owners[0] if owners else "no agent (ask the owner)"
    return False, (
        f"'{rel}' is owned by {owner}, not {agent}. "
        f"Open a GitHub issue for {owner} instead of editing it. See CLAUDE.md, 'Who owns what'."
    )


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        print("path_guard: could not read the tool call; blocking to be safe.", file=sys.stderr)
        return 2
    project_dir = Path(os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or ".")
    ok, reason = decide(event, project_dir, load_rules())
    if ok:
        return 0
    print(reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
