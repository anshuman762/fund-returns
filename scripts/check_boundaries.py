#!/usr/bin/env python3
"""CI check for the project's hard boundaries (see CLAUDE.md).

1. Nothing in expert/ imports from engine/  (the expert must stay independent).
2. Nothing in engine/ or pipeline/ imports an AI library  (code computes every number).

Uses only the standard library. Exit 1 with a plain-language message on any violation.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AI_LIBRARIES = {"anthropic", "openai", "langchain", "langchain_core", "llama_index", "litellm", "google.generativeai"}


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
        elif isinstance(node, ast.ImportFrom) and node.level > 0:
            names.add("." * node.level + (node.module or ""))
    return names


def py_files(folder: str) -> list[Path]:
    base = ROOT / folder
    return sorted(base.rglob("*.py")) if base.exists() else []


def main() -> int:
    problems: list[str] = []

    for f in py_files("expert"):
        for mod in imported_modules(f):
            top = mod.lstrip(".").split(".")[0]
            if top == "engine" or (mod.startswith("..") and "engine" in mod):
                problems.append(f"{f.relative_to(ROOT)} imports '{mod}'. The expert must never import the engine.")

    for folder in ("engine", "pipeline"):
        for f in py_files(folder):
            for mod in imported_modules(f):
                if mod in AI_LIBRARIES or mod.split(".")[0] in AI_LIBRARIES:
                    problems.append(
                        f"{f.relative_to(ROOT)} imports '{mod}'. No AI library may be used where numbers are computed."
                    )

    if problems:
        print("Boundary check failed:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("Boundary check passed: expert is independent of engine; no AI libraries in engine/ or pipeline/.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
