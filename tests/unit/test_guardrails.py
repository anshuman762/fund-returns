"""Tests for the guardrails themselves: the path guard hook and the boundary check."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / ".claude" / "hooks" / "path_guard.py"
BOUNDARIES = ROOT / "scripts" / "check_boundaries.py"


def _load_guard():
    spec = importlib.util.spec_from_file_location("path_guard", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load_guard()
RULES = guard.load_rules()


def _event(path: str, agent: str | None, tool: str = "Edit") -> dict:
    e = {"tool_name": tool, "tool_input": {"file_path": path}}
    if agent:
        e["agent_type"] = agent
    return e


def decide(path: str, agent: str | None, tool: str = "Edit") -> bool:
    ok, _ = guard.decide(_event(path, agent, tool), ROOT, RULES)
    return ok


def test_owners_can_edit_their_own_folders():
    assert decide("engine/returns.py", "quant-agent")
    assert decide("METRICS.md", "fund-expert")
    assert decide("expert/calc.py", "fund-expert")
    assert decide("pipeline/ingest.py", "data-agent")
    assert decide("db/001_init.sql", "data-agent")
    assert decide("tests/unit/test_x.py", "qa-agent")


def test_builders_cannot_touch_the_checks():
    assert not decide("METRICS.md", "quant-agent")
    assert not decide("tests/reference/golden_set.csv", "quant-agent")
    assert not decide("expert/calc.py", "quant-agent")
    assert not decide("tests/reference/golden_set.csv", "qa-agent")


def test_expert_cannot_edit_the_engine():
    assert not decide("engine/returns.py", "fund-expert")


def test_main_session_is_the_lead():
    assert decide("CLAUDE.md", None)
    assert not decide("engine/returns.py", None)
    assert not decide("METRICS.md", None)


def test_readers_and_unknown_agents_cannot_write():
    assert not decide("README.md", "reviewer")
    assert not decide("README.md", "reporter")
    assert not decide("engine/x.py", "general-purpose")


def test_non_edit_tools_and_outside_paths_pass():
    assert decide("engine/x.py", "reporter", tool="Read")
    assert decide("/tmp/scratch.txt", "quant-agent")


def test_hook_exit_codes_end_to_end():
    blocked = subprocess.run(
        [sys.executable, str(GUARD)],
        input=json.dumps({**_event("METRICS.md", "quant-agent"), "cwd": str(ROOT)}),
        capture_output=True,
        text=True,
    )
    assert blocked.returncode == 2
    assert "owned by fund-expert" in blocked.stderr

    allowed = subprocess.run(
        [sys.executable, str(GUARD)],
        input=json.dumps({**_event("engine/x.py", "quant-agent"), "cwd": str(ROOT)}),
        capture_output=True,
        text=True,
    )
    assert allowed.returncode == 0


def test_boundary_check_passes_on_this_repo():
    result = subprocess.run([sys.executable, str(BOUNDARIES)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout
