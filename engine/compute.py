"""Nightly batch: every core metric for every scheme, as of a date (METRICS.md §0.2, §1, §2, §4).

    python -m engine.compute --as-of 2026-12-16 --out metrics.csv                 # NAVs from DATABASE_URL (ts.nav)
    python -m engine.compute --as-of 2026-12-16 --schemes 119551 120503
    python -m engine.compute --as-of 2026-12-16 --navs navs.csv --out metrics.csv  # NAVs from a CSV instead

Output: CSV with ``scheme_code, metric, as_of, value, reason, metrics_version, run_id``, one row per scheme and
metric. ``value`` is a fraction at full float64 precision (0.125 for 12.50%), empty when null; ``reason`` says why.

The as-of date (METRICS.md §0.2): by default each scheme's ``as_of`` is its latest NAV date on or before
``--as-of``, and a scheme with no NAV by then gets no rows. With ``--fixed-as-of`` every scheme is computed as of
``--as-of`` itself, the end NAV found by the lookup rule (§0.3), as for an AMFI comparison date (§7).

The database is read in a read-only transaction, a chunk of schemes at a time; nothing is written to it.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import sys
import time
from collections.abc import Iterable, Iterator, Sequence
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from engine.metrics import METRICS, METRICS_VERSION, NavPanel, compute_many, to_days

OUTPUT_COLUMNS = ["scheme_code", "metric", "as_of", "value", "reason", "metrics_version", "run_id"]
DEFAULT_CHUNK = 1000


def compute_panel(
    panel: NavPanel, as_of: date, metrics: Sequence[str] = METRICS, fixed_as_of: bool = False
) -> pd.DataFrame:
    """Every metric for every scheme in ``panel``. METRICS.md §0.2 picks each scheme's as_of (see module doc)."""
    day = int(to_days([as_of])[0])
    if fixed_as_of:
        pos = np.arange(len(panel.codes), dtype=np.int64)
        days = np.full(len(pos), day, np.int64)
    else:
        pos, days = panel.latest_on_or_before(day)
    frame = compute_many(panel, panel.codes[pos], days.astype("datetime64[D]"), metrics)
    # One block per scheme, metrics in the order asked: the output does not depend on the chunk size.
    return frame.sort_values("scheme_code", kind="stable", ignore_index=True)


def format_rows(frame: pd.DataFrame, run_id: str) -> Iterator[list[str]]:
    """Output rows as text. Values use Python's shortest round-trip float text, so no precision is lost."""
    for code, metric, as_of, value, reason in zip(
        frame["scheme_code"].to_numpy(),
        frame["metric"].to_numpy(),
        frame["as_of"].to_numpy().astype("datetime64[D]").astype(str),
        frame["value"].to_numpy(np.float64),
        frame["reason"].to_numpy(),
        strict=True,
    ):
        yield [
            str(int(code)),
            metric,
            as_of,
            "" if np.isnan(value) else repr(float(value)),
            reason if isinstance(reason, str) else "",
            METRICS_VERSION,
            run_id,
        ]


class Writer:
    """CSV writer for engine output rows (stdout when no path is given).

    A file is written to ``<path>.tmp`` in the same directory and renamed onto ``path`` (``os.replace``, atomic) only
    when the run succeeds, so a failed run never leaves a truncated CSV that looks complete. Use as a context
    manager: leaving the block normally commits, leaving it with an exception removes the temporary file.
    """

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._tmp = path.with_name(path.name + ".tmp") if path else None
        self._file = self._tmp.open("w", newline="", encoding="utf-8") if self._tmp else sys.stdout
        self._csv = csv.writer(self._file, lineterminator="\n")
        self._csv.writerow(OUTPUT_COLUMNS)
        self.rows = 0

    def write(self, frame: pd.DataFrame, run_id: str) -> None:
        for row in format_rows(frame, run_id):
            self._csv.writerow(row)
            self.rows += 1

    def commit(self) -> None:
        """Finish the output: close the temporary file and atomically move it onto the output path."""
        if self._tmp is None:
            self._file.flush()
            return
        self._file.close()
        os.replace(self._tmp, self._path)

    def abort(self) -> None:
        """Discard the output: close and remove the temporary file. The output path is left untouched."""
        if self._tmp is None:
            return
        self._file.close()
        self._tmp.unlink(missing_ok=True)

    def __enter__(self) -> Writer:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is None:
            self.commit()
        else:
            self.abort()


def chunks(items: Sequence[int], size: int) -> Iterator[Sequence[int]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def db_panels(url: str, as_of: date, schemes: Sequence[int] | None, chunk: int) -> Iterator[NavPanel]:
    """NAVs from ts.nav up to ``as_of``, ``chunk`` schemes at a time, in one read-only transaction.

    NAVs leave the database as NUMERIC text and are rounded once to float64 by :func:`read_navs`. Each scheme's rows
    come back as one CSV text block (``string_agg``), so the client handles one row per scheme, not per NAV.
    """
    import psycopg  # only needed when reading the database

    query = (
        "SELECT string_agg(scheme_code::text || ',' || nav_date::text || ',' || nav::text, E'\\n' ORDER BY nav_date) "
        "FROM ts.nav WHERE scheme_code = ANY(%s) AND nav_date <= %s GROUP BY scheme_code ORDER BY scheme_code"
    )
    with psycopg.connect(url, autocommit=False) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            if schemes is None:
                cur.execute("SELECT scheme_code FROM ref.scheme ORDER BY scheme_code")
                schemes = [r[0] for r in cur.fetchall()]
            for part in chunks(list(schemes), chunk):
                cur.execute(query, (list(part), as_of))
                blocks = [r[0] for r in cur.fetchall()]
                if blocks:
                    yield NavPanel.from_frame(read_navs(io.StringIO("\n".join(blocks))))
        conn.rollback()


def read_navs(source: Path | io.StringIO, header: bool = False) -> pd.DataFrame:
    """A NAV CSV ``scheme_code, nav_date, nav`` as a frame. Each NAV's decimal text is rounded once to float64
    (``float_precision="round_trip"``: correctly rounded, unlike the fast default parser)."""
    return pd.read_csv(
        source,
        names=None if header else ["scheme_code", "nav_date", "nav"],
        header=0 if header else None,
        dtype={"scheme_code": np.int64, "nav_date": str, "nav": np.float64},
        float_precision="round_trip",
    )


def csv_panels(path: Path, as_of: date, schemes: Sequence[int] | None, chunk: int) -> Iterator[NavPanel]:
    """NAVs from a CSV with a header ``scheme_code, nav_date, nav``."""
    frame = read_navs(path, header=True)
    if schemes is not None:
        frame = frame[frame["scheme_code"].isin(schemes)]
    frame = frame[to_days(frame["nav_date"].to_numpy()) <= to_days([as_of])[0]] if len(frame) else frame
    codes = np.unique(frame["scheme_code"].to_numpy())
    for part in chunks(codes, chunk):
        yield NavPanel.from_frame(frame[frame["scheme_code"].isin(part)])


def run(
    panels: Iterable[NavPanel],
    as_of: date,
    writer: Writer,
    run_id: str,
    metrics: Sequence[str] = METRICS,
    fixed_as_of: bool = False,
) -> dict[str, float]:
    """Compute and write every chunk. Returns timings and counts."""
    stats = {"schemes": 0, "nav_rows": 0, "rows": 0, "read_s": 0.0, "compute_s": 0.0, "write_s": 0.0}
    it = iter(panels)
    while True:
        t0 = time.perf_counter()
        panel = next(it, None)
        t1 = time.perf_counter()
        stats["read_s"] += t1 - t0
        if panel is None:
            return stats
        frame = compute_panel(panel, as_of, metrics, fixed_as_of)
        t2 = time.perf_counter()
        writer.write(frame, run_id)
        stats["write_s"] += time.perf_counter() - t2
        stats["compute_s"] += t2 - t1
        stats["schemes"] += len(panel.codes)
        stats["nav_rows"] += len(panel.navs)
        stats["rows"] += len(frame)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Compute the core returns (METRICS.md §1, §2, §4) for every scheme.")
    p.add_argument("--as-of", required=True, type=date.fromisoformat, help="run date, YYYY-MM-DD")
    p.add_argument("--schemes", type=int, nargs="+", help="only these scheme codes")
    p.add_argument("--metrics", nargs="+", choices=METRICS, default=list(METRICS), help="only these metrics")
    p.add_argument("--out", type=Path, help="output CSV (default: standard output)")
    p.add_argument("--navs", type=Path, help="read NAVs from this CSV instead of DATABASE_URL")
    p.add_argument("--run-id", default="local", help="run id stored on every row (the pipeline run id)")
    p.add_argument("--fixed-as-of", action="store_true", help="compute every scheme as of --as-of itself (§7)")
    p.add_argument("--chunk", type=int, default=DEFAULT_CHUNK, help="schemes per chunk (memory bound)")
    args = p.parse_args(argv)

    if args.navs:
        panels = csv_panels(args.navs, args.as_of, args.schemes, args.chunk)
    else:
        url = os.environ.get("DATABASE_URL")
        if not url:
            print("DATABASE_URL is not set (or pass --navs).", file=sys.stderr)
            return 2
        panels = db_panels(url, args.as_of, args.schemes, args.chunk)

    try:
        with Writer(args.out) as writer:
            stats = run(panels, args.as_of, writer, args.run_id, args.metrics, args.fixed_as_of)
    except Exception as exc:
        print(
            f"engine.compute: run {args.run_id} FAILED (as of {args.as_of.isoformat()}, METRICS.md {METRICS_VERSION}): "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        raise
    print(
        f"engine.compute: {stats['schemes']} schemes, {stats['nav_rows']} NAV rows, {stats['rows']} metric rows; "
        f"read {stats['read_s']:.1f}s, compute {stats['compute_s']:.1f}s, write {stats['write_s']:.1f}s "
        f"(METRICS.md {METRICS_VERSION}, run {args.run_id})",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
