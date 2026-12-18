"""Nightly batch: every core metric for every scheme, as of a date (METRICS.md §0.2, §1, §2, §4).

    python -m engine.compute --as-of 2026-12-16 --out metrics.csv                 # NAVs from DATABASE_URL (ts.nav)
    python -m engine.compute --as-of 2026-12-16 --schemes 119551 120503
    python -m engine.compute --as-of 2026-12-16 --navs navs.csv --out metrics.csv  # NAVs from a CSV instead

Output: CSV with ``scheme_code, metric, as_of, value, reason, metrics_version, run_id, total_invested, final_value,
gain, inactive``, one row per scheme and metric. ``value`` is a fraction at full float64 precision (0.125 for 12.50%),
empty when null; ``reason`` says why. Numbers are Python's shortest round-trip float text.

- ``total_invested, final_value, gain`` (rupees): METRICS.md §4 step 6 for SIP metrics. Also filled when only the XIRR
  is null (``xirr_undefined_single_date``, ``stale_instalment``, ``xirr_no_root_in_bracket``); empty for
  ``insufficient_history``, ``stale_start`` and ``no_nav_on_or_after`` and for every non-SIP metric (§4, 1.3.0).
- ``inactive``: ``true`` when the scheme's last NAV (the latest NAV read, on or before ``--as-of``) is more than 7
  calendar days before ``--run-date`` (default: today in IST), else ``false``; exactly 7 days is active (§0.6, 1.3.0).

The as-of date (METRICS.md §0.2): by default each scheme's ``as_of`` is its latest NAV date on or before
``--as-of``, and a scheme with no NAV by then gets no rows. With ``--fixed-as-of`` every scheme is computed as of
``--as-of`` itself, the end NAV found by the lookup rule (§0.3), as for an AMFI comparison date (§7).

The database is read in a read-only transaction, a chunk of schemes at a time and only the history the metrics can
use (see ``db_panels``); nothing is written to it.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import sys
import time
from collections.abc import Iterable, Iterator, Sequence
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from engine.metrics import METRICS, METRICS_VERSION, STALE_DAYS, NavPanel, compute_many, to_days

#: The first seven columns are those of METRICS.md 1.2.1 and earlier, in the same order; 1.3.0 appends four.
OUTPUT_COLUMNS = [
    "scheme_code",
    "metric",
    "as_of",
    "value",
    "reason",
    "metrics_version",
    "run_id",
    "total_invested",
    "final_value",
    "gain",
    "inactive",
]
DEFAULT_CHUNK = 500
#: METRICS.md §0.6: the run date is the IST date of the pipeline run.
IST = ZoneInfo("Asia/Kolkata")
#: METRICS.md §0.6: inactive when the last NAV is more than this many calendar days before the run date (same 7 days
#: as §0.3 and §4).
INACTIVE_DAYS = STALE_DAYS
#: SIP totals in the output, frame column -> CSV column (METRICS.md §4 step 6).
TOTALS = {"total_invested": "total_invested", "final_value": "final_value", "absolute_gain": "gain"}


def today_ist() -> date:
    """METRICS.md §0.6: the run date, the current date in IST."""
    return datetime.now(IST).date()


def inactive_flags(panel: NavPanel, pos: np.ndarray, as_of_day: int, run_date: date) -> np.ndarray:
    """METRICS.md §0.6: per scheme position, whether its last NAV is more than 7 calendar days before ``run_date``.

    The last NAV is the scheme's latest NAV in ``panel`` on or before ``as_of_day``. Exactly 7 days is active. Returns
    an object array of True/False, or None for a scheme with no NAV by ``as_of_day`` (it has no last NAV).
    """
    i = panel.last_on_or_before(pos, np.full(len(pos), as_of_day, np.int64))
    run_day = int(to_days([run_date])[0])
    gap = run_day - panel.days[np.maximum(i, 0)] if len(panel.days) else np.zeros(len(pos), np.int64)
    flags = (gap > INACTIVE_DAYS).astype(object)
    flags[i < 0] = None
    return flags


def compute_panel(
    panel: NavPanel,
    as_of: date,
    metrics: Sequence[str] = METRICS,
    fixed_as_of: bool = False,
    run_date: date | None = None,
) -> pd.DataFrame:
    """Every metric for every scheme in ``panel``. METRICS.md §0.2 picks each scheme's as_of (see module doc).

    Columns: ``scheme_code, metric, as_of, value, reason``, the SIP totals of METRICS.md §4 step 6
    (``total_invested, final_value, absolute_gain``) and, when ``run_date`` is given, ``inactive`` (§0.6).
    """
    day = int(to_days([as_of])[0])
    if fixed_as_of:
        pos = np.arange(len(panel.codes), dtype=np.int64)
        days = np.full(len(pos), day, np.int64)
    else:
        pos, days = panel.latest_on_or_before(day)
    metrics = list(metrics)
    frame = compute_many(panel, panel.codes[pos], days.astype("datetime64[D]"), metrics, details=True)
    frame = frame[["scheme_code", "metric", "as_of", "value", "reason", *TOTALS]]
    if run_date is not None:
        # compute_many returns one block per metric, schemes in ``pos`` order within each block.
        frame = frame.assign(inactive=np.tile(inactive_flags(panel, pos, day, run_date), len(metrics)))
    # One block per scheme, metrics in the order asked: the output does not depend on the chunk size.
    return frame.sort_values("scheme_code", kind="stable", ignore_index=True)


def _number(value: float) -> str:
    """Shortest round-trip float text (no precision lost), empty for NaN (null)."""
    return "" if np.isnan(value) else repr(float(value))


def _flag(value: object) -> str:
    return "" if value is None or value is pd.NA else ("true" if bool(value) else "false")


def format_rows(frame: pd.DataFrame, run_id: str) -> Iterator[list[str]]:
    """Output rows as text, columns as :data:`OUTPUT_COLUMNS`. Numbers use Python's shortest round-trip float text,
    so no precision is lost. A frame without the SIP totals or ``inactive`` columns leaves those fields empty."""
    n = len(frame)
    empty = np.full(n, np.nan)
    totals = [frame[k].to_numpy(np.float64) if k in frame else empty for k in TOTALS]
    inactive = frame["inactive"].to_numpy() if "inactive" in frame else np.full(n, None, dtype=object)
    for code, metric, as_of, value, reason, invested, final, gain, flag in zip(
        frame["scheme_code"].to_numpy(),
        frame["metric"].to_numpy(),
        frame["as_of"].to_numpy().astype("datetime64[D]").astype(str),
        frame["value"].to_numpy(np.float64),
        frame["reason"].to_numpy(),
        *totals,
        inactive,
        strict=True,
    ):
        yield [
            str(int(code)),
            metric,
            as_of,
            _number(value),
            reason if isinstance(reason, str) else "",
            METRICS_VERSION,
            run_id,
            _number(invested),
            _number(final),
            _number(gain),
            _flag(flag),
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


#: Days of NAV history the metrics can look back from a scheme's as-of date: the longest period is 5 years (1,826 or
#: 1,827 days, METRICS.md §0.4, §2, §4) plus the 7 days of the lookup rule (§0.3); the rest is margin.
LOOKBACK_DAYS = 1840

#: One chunk of schemes, windowed. For each scheme code in ``%(codes)s``, ``base`` is its as-of date (the latest NAV
#: on or before ``%(as_of)s``, or ``%(as_of)s`` itself when fixed). The window starts ``LOOKBACK_DAYS`` before
#: ``base`` and also takes the one NAV just before it (the "anchor"), so a start date older than the window still gets
#: the same answer: an older NAV is more than 7 days before any start the metrics ask for (``stale_start``), and a
#: scheme with any earlier NAV is not "young" (``insufficient_history``). Day numbers (days since 1970-01-01) leave the
#: database as integers, NAVs as NUMERIC text.
_WINDOW_QUERY = """
SELECT n.scheme_code, (n.nav_date - DATE '1970-01-01') AS day, n.nav
FROM (
    SELECT c.code AS scheme_code,
           CASE WHEN %(fixed)s THEN %(as_of)s::date ELSE
               (SELECT max(nav_date) FROM ts.nav WHERE scheme_code = c.code AND nav_date <= %(as_of)s::date)
           END AS base
    FROM unnest(%(codes)s::bigint[]) AS c(code)
) b
CROSS JOIN LATERAL (
    SELECT COALESCE(
        (SELECT max(nav_date) FROM ts.nav WHERE scheme_code = b.scheme_code AND nav_date < b.base - %(lookback)s),
        b.base - %(lookback)s) AS lo
) w
JOIN ts.nav n ON n.scheme_code = b.scheme_code AND n.nav_date >= w.lo AND n.nav_date <= %(as_of)s::date
WHERE b.base IS NOT NULL
ORDER BY n.scheme_code, n.nav_date
"""


def db_panels(
    url: str, as_of: date, schemes: Sequence[int] | None, chunk: int, fixed_as_of: bool = False
) -> Iterator[NavPanel]:
    """NAVs from ts.nav up to ``as_of``, ``chunk`` schemes at a time, in one read-only transaction.

    Memory is bounded two ways. Only the history the metrics can use is read: per scheme, :data:`LOOKBACK_DAYS` back
    from its as-of date (METRICS.md §0.2) plus one anchor NAV before that (see ``_WINDOW_QUERY``), so every metric
    value equals the one from the full history. And the rows stream through ``COPY`` as compact text (integer day
    numbers, no per-row Python objects). NAVs leave the database as NUMERIC text and are rounded once to float64
    (``float_precision="round_trip"``, as in :func:`read_navs`). With ``fixed_as_of`` the window is measured back from
    ``as_of`` itself (METRICS.md §0.2).
    """
    import psycopg  # only needed when reading the database

    with psycopg.connect(url, autocommit=False) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            if schemes is None:
                cur.execute("SELECT scheme_code FROM ref.scheme ORDER BY scheme_code")
                schemes = [r[0] for r in cur.fetchall()]
            for part in chunks(sorted(set(schemes)), chunk):
                params = {"codes": list(part), "as_of": as_of, "fixed": fixed_as_of, "lookback": LOOKBACK_DAYS}
                buf = io.BytesIO()
                with cur.copy(f"COPY ({_WINDOW_QUERY}) TO STDOUT WITH (FORMAT csv)", params) as copy:
                    for data in copy:
                        buf.write(data)
                if buf.tell():
                    buf.seek(0)
                    frame = pd.read_csv(
                        buf,
                        names=["scheme_code", "day", "nav"],
                        dtype={"scheme_code": np.int64, "day": np.int64, "nav": np.float64},
                        float_precision="round_trip",
                    )
                    del buf
                    yield NavPanel.from_arrays(
                        frame["scheme_code"].to_numpy(), frame["day"].to_numpy(), frame["nav"].to_numpy()
                    )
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
    run_date: date | None = None,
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
        frame = compute_panel(panel, as_of, metrics, fixed_as_of, run_date)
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
    p.add_argument(
        "--run-date",
        type=date.fromisoformat,
        default=None,
        help="IST date of the pipeline run, for the inactive mark (§0.6); default: today in IST",
    )
    args = p.parse_args(argv)
    run_date = args.run_date or today_ist()

    if args.navs:
        panels = csv_panels(args.navs, args.as_of, args.schemes, args.chunk)
    else:
        url = os.environ.get("DATABASE_URL")
        if not url:
            print("DATABASE_URL is not set (or pass --navs).", file=sys.stderr)
            return 2
        panels = db_panels(url, args.as_of, args.schemes, args.chunk, args.fixed_as_of)

    try:
        with Writer(args.out) as writer:
            stats = run(panels, args.as_of, writer, args.run_id, args.metrics, args.fixed_as_of, run_date)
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
        f"(METRICS.md {METRICS_VERSION}, run {args.run_id}, run date {run_date.isoformat()})",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
