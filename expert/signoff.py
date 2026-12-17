"""Engine vs expert sign-off: recompute each engine output with expert.calc and compare at relative 1e-7.

    python -m expert.signoff --golden tests/reference/golden_set.csv --out signoff.md
    python -m expert.signoff --golden tests/reference/golden_set.csv --engine engine_outputs.csv --out signoff.md
    python -m expert.signoff --engine engine_outputs.csv --navs navs.csv
    DATABASE_URL=... python -m expert.signoff --engine engine_outputs.csv      # NAVs read from ts.nav, read-only

Inputs

- ``--engine``: CSV with columns ``scheme_code, metric, as_of, value`` and optionally ``reason``. ``value`` is a
  fraction (0.125 for 12.50%); an empty value, ``null`` or ``NaN`` means the engine returned null.
- ``--golden``: the golden set (``tests/reference/golden_set.csv``). Each row's ``expected_value`` is checked
  against expert.calc (the fixture self-check), and, when ``--engine`` is given, the engine must have produced a row
  for every golden ``(scheme_code, metric, as_of)``. A golden row's ``nav_file`` says where its NAVs are.
- ``--navs``: CSV ``scheme_code, nav_date, nav`` for schemes not covered by a golden ``nav_file``. Without it, NAVs
  come from ``DATABASE_URL`` (``ts.nav``) in a read-only transaction.

Rules (METRICS.md §0.5, CLAUDE.md "Numbers and precision")

- PASS when ``|engine − expert| / |expert| ≤ 1e-7``.
- When the expert value is exactly 0, PASS only if the engine value is exactly 0 (a relative difference is
  undefined there; see the open question in expert/calc.py).
- Both null: PASS if the engine gave no reason or the same reason. One null and not the other: FAIL.

Exit status: 0 if every row passes, 1 if any row fails, 2 on unusable input.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

from expert import calc

ROOT = Path(__file__).resolve().parents[1]
TOLERANCE = Decimal("1e-7")
NULLS = {"", "null", "none", "nan"}

NavLoader = Callable[[int], list[tuple[date, Decimal]]]


@dataclass
class Row:
    source: str  # "engine" or "golden" (fixture self-check)
    ref: str  # golden case id, or engine CSV line number
    scheme_code: int
    metric: str
    as_of: date
    other_value: Decimal | None  # the engine's (or the fixture's) value
    other_reason: str | None
    expert_value: Decimal | None = None
    expert_reason: str | None = None
    rel_diff: Decimal | None = None
    verdict: str = ""
    note: str = ""


def parse_value(text: str | None) -> Decimal | None:
    if text is None or text.strip().lower() in NULLS:
        return None
    try:
        value = Decimal(text.strip())
    except InvalidOperation as exc:
        raise ValueError(f"not a number: {text!r}") from exc
    if not value.is_finite():
        return None
    return value


def compare(row: Row) -> None:
    """Fill the verdict of one row (PASS or FAIL) from the two values."""
    e, x = row.other_value, row.expert_value
    if x is None and e is None:
        if row.other_reason and row.expert_reason and row.other_reason != row.expert_reason:
            row.verdict, row.note = "FAIL", "both null, different reasons"
        else:
            row.verdict = "PASS"
        return
    if x is None or e is None:
        row.verdict = "FAIL"
        row.note = "expert is null" if x is None else f"{row.source} is null"
        return
    with localcontext(calc.CTX):
        if x == 0:
            row.rel_diff = Decimal(0) if e == 0 else None
            row.verdict = "PASS" if e == 0 else "FAIL"
            if e != 0:
                row.note = "expert value is exactly 0; relative difference undefined"
            return
        row.rel_diff = abs(e - x) / abs(x)
    row.verdict = "PASS" if row.rel_diff <= TOLERANCE else "FAIL"


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def nav_csv_loader(path: Path) -> dict[int, list[tuple[date, Decimal]]]:
    by_code: dict[int, list[tuple[date, Decimal]]] = {}
    for rec in read_csv(path):
        by_code.setdefault(int(rec["scheme_code"]), []).append(
            (date.fromisoformat(rec["nav_date"]), calc.parse_nav(rec["nav"]))
        )
    for series in by_code.values():
        series.sort()
    return by_code


def db_loader(url: str) -> NavLoader:
    """NAVs from ts.nav, one scheme at a time, in a read-only transaction. psycopg returns NUMERIC as Decimal."""
    import psycopg  # only needed when reading the database

    conn = psycopg.connect(url, autocommit=False)
    conn.read_only = True

    def load(code: int) -> list[tuple[date, Decimal]]:
        with conn.cursor() as cur:
            cur.execute("SELECT nav_date, nav FROM ts.nav WHERE scheme_code = %s ORDER BY nav_date", (code,))
            return [(d, Decimal(n)) for d, n in cur.fetchall()]

    return load


class Navs:
    """Finds the NAV series of a scheme: golden nav_file first, then --navs, then the database."""

    def __init__(self, golden_files: dict[int, Path], navs_csv: Path | None, database_url: str | None) -> None:
        self.golden_files = golden_files
        self.navs_csv = nav_csv_loader(navs_csv) if navs_csv else None
        self.database_url = database_url
        self._db: NavLoader | None = None
        self._files: dict[Path, dict[int, list[tuple[date, Decimal]]]] = {}
        self._cache: dict[int, list[tuple[date, Decimal]]] = {}

    def get(self, code: int) -> list[tuple[date, Decimal]]:
        if code in self._cache:
            return self._cache[code]
        series: list[tuple[date, Decimal]] | None = None
        if code in self.golden_files:
            path = self.golden_files[code]
            if path not in self._files:
                self._files[path] = nav_csv_loader(path)
            series = self._files[path].get(code)
        if series is None and self.navs_csv is not None:
            series = self.navs_csv.get(code)
        if series is None and self.database_url:
            if self._db is None:
                self._db = db_loader(self.database_url)
            series = self._db(code)
        if series is None:
            raise LookupError(f"no NAV source for scheme {code} (no golden nav_file, --navs or DATABASE_URL)")
        self._cache[code] = series
        return series


def recompute(rows: Iterable[Row], navs: Navs) -> None:
    for row in rows:
        try:
            result = calc.compute(navs.get(row.scheme_code), row.metric, row.as_of)
        except (LookupError, ValueError) as exc:
            row.verdict, row.note = "FAIL", f"expert could not compute: {exc}"
            continue
        row.expert_value, row.expert_reason = result.value, result.reason
        compare(row)


def fmt(x: Decimal | None) -> str:
    return "null" if x is None else str(x)


def report(rows: list[Row], header_notes: list[str]) -> str:
    fails = [r for r in rows if r.verdict == "FAIL"]
    lines = [
        "# Expert sign-off",
        "",
        f"METRICS.md version {calc.METRICS_VERSION}. Tolerance: relative difference at most {TOLERANCE}.",
        "",
        f"**Result: {'FAIL' if fails else 'PASS'}** ({len(rows) - len(fails)} of {len(rows)} rows pass).",
        "",
        *header_notes,
        "",
        "| Verdict | Source | Ref | Scheme | Metric | As of | Other value | Expert value | Relative diff | Note |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in sorted(rows, key=lambda r: (r.verdict != "FAIL", r.source, r.ref)):
        other = fmt(r.other_value) + (f" ({r.other_reason})" if r.other_reason else "")
        expert = fmt(r.expert_value) + (f" ({r.expert_reason})" if r.expert_reason else "")
        lines.append(
            f"| {r.verdict} | {r.source} | {r.ref} | {r.scheme_code} | {r.metric} | {r.as_of} | {other} | {expert} "
            f"| {fmt(r.rel_diff)} | {r.note} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Engine vs expert sign-off at relative 1e-7.")
    p.add_argument("--golden", type=Path, help="golden set CSV (tests/reference/golden_set.csv)")
    p.add_argument("--engine", type=Path, help="engine outputs CSV: scheme_code, metric, as_of, value[, reason]")
    p.add_argument("--navs", type=Path, help="NAV CSV: scheme_code, nav_date, nav")
    p.add_argument("--out", type=Path, help="write the markdown report here")
    args = p.parse_args(argv)
    if not args.golden and not args.engine:
        p.error("give --golden, --engine or both")

    rows: list[Row] = []
    notes: list[str] = []
    golden_files: dict[int, Path] = {}
    golden_keys: list[tuple[str, int, str, date]] = []
    try:
        if args.golden:
            for rec in read_csv(args.golden):
                code, as_of = int(rec["scheme_code"]), date.fromisoformat(rec["as_of"])
                if rec.get("nav_file"):
                    golden_files[code] = ROOT / rec["nav_file"]
                golden_keys.append((rec["case_id"], code, rec["metric"], as_of))
                rows.append(
                    Row(
                        "golden",
                        rec["case_id"],
                        code,
                        rec["metric"],
                        as_of,
                        parse_value(rec.get("expected_value")),
                        rec.get("expected_reason") or None,
                    )
                )
            notes.append(f"Fixture self-check: {len(golden_keys)} golden rows recomputed by expert.calc.")
        if args.engine:
            engine_rows = read_csv(args.engine)
            seen = set()
            for n, rec in enumerate(engine_rows, start=2):
                code, as_of = int(rec["scheme_code"]), date.fromisoformat(rec["as_of"])
                seen.add((code, rec["metric"], as_of))
                rows.append(
                    Row(
                        "engine",
                        f"line {n}",
                        code,
                        rec["metric"],
                        as_of,
                        parse_value(rec.get("value")),
                        (rec.get("reason") or "").strip() or None,
                    )
                )
            for case_id, code, metric, as_of in golden_keys:
                if (code, metric, as_of) not in seen:
                    rows.append(
                        Row(
                            "engine",
                            case_id,
                            code,
                            metric,
                            as_of,
                            None,
                            None,
                            verdict="FAIL",
                            note="engine produced no row for this golden case",
                        )
                    )
            notes.append(f"Engine comparison: {len(engine_rows)} engine rows.")
        elif (ROOT / "engine").exists():
            notes.append("engine/ exists but no engine outputs were supplied (--engine): the comparison cannot run.")
            rows.append(
                Row(
                    "engine",
                    "-",
                    0,
                    "-",
                    date.min,
                    None,
                    None,
                    verdict="FAIL",
                    note="no engine outputs supplied; the workflow must produce them",
                )
            )
        else:
            notes.append("No engine/ folder yet and no engine outputs: only the fixture self-check ran.")
        navs = Navs(golden_files, args.navs, os.environ.get("DATABASE_URL"))
    except (KeyError, ValueError, OSError) as exc:
        print(f"Unusable input: {exc}", file=sys.stderr)
        return 2

    recompute([r for r in rows if not r.verdict], navs)
    text = report(rows, notes)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 1 if any(r.verdict == "FAIL" for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
