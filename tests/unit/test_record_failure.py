"""A failed run must surface its original error even when marking the run failed also fails.

No database: pipeline.db functions are replaced with fakes.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from pipeline import amfi, backfill, db, ingest_daily, load, recheck


class ConnectionLost(Exception):
    pass


class FakeConn:
    def __enter__(self) -> FakeConn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def _finish_run_that_fails(*_args, **_kwargs):
    raise ConnectionLost("server closed the connection unexpectedly")


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    calls: list[tuple] = []
    monkeypatch.setattr(db, "connect", lambda *a, **k: FakeConn())
    monkeypatch.setattr(db, "start_run", lambda *a, **k: calls.append(("start_run", a[1])) or 7)
    monkeypatch.setattr(db, "land_raw_file", lambda *a, **k: True)
    monkeypatch.setattr(db, "update_run", lambda *a, **k: None)
    monkeypatch.setattr(db, "covered_windows", lambda *a, **k: [])
    monkeypatch.setattr(db, "finish_run", _finish_run_that_fails)
    return calls


def test_record_failure_does_not_raise_when_finish_run_fails(fake_db, capsys):
    original = ValueError("the real problem")
    load.record_failure(FakeConn(), 7, original)  # must not raise the secondary error
    err = capsys.readouterr().err
    assert "the real problem" in err
    assert "ConnectionLost" in err


def test_record_failure_passes_original_error_text_to_finish_run(monkeypatch):
    seen: dict = {}

    def finish_run(conn, run_id, status, counts=None, error=None):
        seen.update(run_id=run_id, status=status, error=error)

    monkeypatch.setattr(db, "finish_run", finish_run)
    load.record_failure(FakeConn(), 9, KeyError("missing column"))
    assert seen["run_id"] == 9
    assert seen["status"] == "failed"
    assert "KeyError" in seen["error"] and "missing column" in seen["error"]


def test_daily_ingest_reraises_original_error_when_finish_run_fails(fake_db, tmp_path: Path):
    bad = tmp_path / "not_amfi.txt"
    bad.write_bytes(b"<html>Service unavailable</html>\n")
    with pytest.raises(amfi.ParseError):
        ingest_daily.run(file_path=bad, today=date(2026, 12, 17))
    assert fake_db == [("start_run", ingest_daily.JOB)]


def test_backfill_reraises_original_error_when_finish_run_fails(fake_db, monkeypatch, tmp_path: Path):
    # Before the first window the backfill looks for orphan 'running' rows and for rows still to re-check
    # (METRICS.md 8.3.7). Neither exists here, so the re-check itself must not run.
    monkeypatch.setattr(db, "stale_running_runs", lambda *a, **k: fake_db.append(("stale_running_runs",)) or [])
    monkeypatch.setattr(recheck, "pending", lambda *a, **k: fake_db.append(("pending",)) or (0, 0))

    def no_recheck(*_a, **_k):
        raise AssertionError("the re-check ran with nothing pending")

    monkeypatch.setattr(recheck, "run_recheck", no_recheck)
    (tmp_path / "2006-04-03_2006-04-04.txt").write_bytes(b"not an AMFI file\n")
    with pytest.raises(amfi.ParseError):
        backfill.run(date(2006, 4, 3), date(2006, 4, 4), window_days=2, sleep_s=0, file_dir=tmp_path)
    assert fake_db == [("stale_running_runs",), ("pending",), ("start_run", backfill.JOB)]
