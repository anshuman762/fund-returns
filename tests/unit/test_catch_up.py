"""The catch-up window, and the nightly cron command that runs it."""

from __future__ import annotations

import re
import subprocess
from datetime import date, timedelta
from pathlib import Path

import pytest

from pipeline import nightly_metrics
from pipeline.catch_up import DEFAULT_DAYS, window_start

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 28)
JOBS = ["catch_up", "ingest_daily", "nightly_metrics", "export_site"]


def test_usual_window_is_the_last_n_days():
    assert window_start(TODAY, 7, None) == date(2026, 12, 21)
    assert window_start(TODAY, 7, TODAY - timedelta(days=2)) == date(2026, 12, 21)  # ran last night


@pytest.mark.parametrize("missed", [0, 1, 5, 40])
@pytest.mark.parametrize("days", [1, 2, 7])
def test_every_date_gets_a_final_read_however_long_the_outage(days, missed):
    """Final read: on a night when the date is at least ``days`` days old, so late publishers have had their time."""
    offsets = [*range(30), *range(30 + missed, 75 + missed)]
    settled: set[date] = set()
    last_end = None
    for night in (TODAY + timedelta(days=i) for i in offsets):
        d = window_start(night, days, last_end)
        while d <= night - timedelta(days=days):
            settled.add(d)
            d += timedelta(days=1)
        last_end = night - timedelta(days=1)
    due = {TODAY + timedelta(days=i) for i in range(offsets[-1] - days + 1)}
    assert due - settled == set()


@pytest.mark.parametrize("days", [0, -1, 91])
def test_days_out_of_range_is_refused(days):
    with pytest.raises(ValueError, match="between 1 and 90"):
        window_start(TODAY, days, None)


def test_window_does_not_outlast_the_month_end_recompute():
    """A month-end NAV added later than the last recompute would never reach the stored month-end snapshot."""
    assert DEFAULT_DAYS <= nightly_metrics.RECOMPUTE_DAYS


@pytest.mark.parametrize("failing", [None, *JOBS])
def test_cron_command_runs_every_job_in_order_and_reports_any_failure(tmp_path, failing):
    text = (ROOT / "infra" / "render.yaml").read_text(encoding="utf-8")
    command = re.search(r"^\s*startCommand: (.+)$", text, re.MULTILINE)
    assert command is not None
    fake = tmp_path / "python"
    fake.write_text(f'#!/bin/bash\necho "$2"\n[ "$2" != "pipeline.{failing}" ]\n', encoding="utf-8")
    fake.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    done = subprocess.run(["bash", "-c", command[1]], env=env, capture_output=True, text=True)
    assert done.stdout.split() == [f"pipeline.{job}" for job in JOBS]
    assert (done.returncode != 0) == (failing is not None)
