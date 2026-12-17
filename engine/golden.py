"""Engine outputs for the golden set, for the expert sign-off (METRICS.md §0.5: engine vs expert at relative 1e-7).

    python -m engine.golden --out engine_outputs.csv
    python -m expert.signoff --golden tests/reference/golden_set.csv --engine engine_outputs.csv --out signoff.md

Reads the golden set (``case_id, scheme_code, metric, as_of, ..., nav_file``) and each case's NAV file, and computes
every golden ``(scheme_code, metric, as_of)`` with the engine. Expected values in the golden set are never read:
the comparison is the sign-off's job. With ``--all-metrics`` every core metric is also computed for each golden
``(scheme_code, as_of)`` pair, so the sign-off checks more rows than the golden cases alone.

Output columns are those of :mod:`engine.compute` (``scheme_code, metric, as_of, value, reason, metrics_version,
run_id``, then ``total_invested, final_value, gain, inactive``). The SIP totals (METRICS.md §4 step 6) are filled as
in the nightly batch; ``inactive`` (§0.6) is left empty because the golden set has no run date. The sign-off reads
columns by name, so the appended columns do not change what it compares. NAVs are read from the CSV text with one
correct rounding to float64.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

from engine.compute import Writer, read_navs
from engine.metrics import METRICS, NavPanel, compute_many

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_GOLDEN = ROOT / "tests" / "reference" / "golden_set.csv"


def golden_outputs(golden: Path, all_metrics: bool = False) -> pd.DataFrame:
    """Engine rows for every golden case (and, with ``all_metrics``, every core metric of each case's scheme)."""
    cases = pd.read_csv(golden, dtype=str, keep_default_na=False)
    frames = []
    for nav_file, group in cases.groupby("nav_file", sort=True):
        if not nav_file:
            raise ValueError("a golden case has no nav_file; the engine needs the NAVs it was computed on")
        panel = NavPanel.from_frame(read_navs(ROOT / nav_file, header=True))
        keys = group[["scheme_code", "as_of"]].drop_duplicates()
        metrics = list(METRICS) if all_metrics else sorted(set(group["metric"]))
        out = compute_many(panel, keys["scheme_code"].astype(int), keys["as_of"], metrics, details=True)
        if not all_metrics:
            wanted = set(zip(group["scheme_code"].astype(int), group["metric"], group["as_of"], strict=True))
            mask = [
                (c, m, str(a)[:10]) in wanted
                for c, m, a in zip(out["scheme_code"], out["metric"], out["as_of"].astype(str), strict=True)
            ]
            out = out[mask]
        frames.append(out)
    result = pd.concat(frames, ignore_index=True)
    return result.sort_values(["scheme_code", "as_of", "metric"], kind="stable", ignore_index=True)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Engine outputs for the golden set (input to python -m expert.signoff).")
    p.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN, help="golden set CSV")
    p.add_argument("--out", type=Path, help="output CSV (default: standard output)")
    p.add_argument("--run-id", default="golden", help="run id stored on every row")
    p.add_argument("--all-metrics", action="store_true", help="every core metric for each golden scheme and date")
    args = p.parse_args(argv)
    frame = golden_outputs(args.golden, args.all_metrics)
    with Writer(args.out) as writer:
        writer.write(frame, args.run_id)
    print(f"engine.golden: {writer.rows} rows", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
