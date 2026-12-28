"""pipeline.catch_up against a real PostgreSQL database: it adds the NAVs the daily file missed, nothing else.

The first test replays the shape of 2026-12-18..24, when the daily load was held on two nights: the 18th is stored, the
21st and 22nd are missing, the 23rd and 24th were loaded afterwards. Skipped when DATABASE_URL is not set.
"""

from __future__ import annotations

import os
import signal
from datetime import date, timedelta

import pytest

from tests.integration.test_ingest_db import _rows, _scalar, _snapshot, fresh_db, pytestmark  # noqa: F401

HEADER = (
    "Scheme Code;Scheme Name;Plan;Option;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;Net Asset Value;Date\n\n"
    "Open Ended Schemes ( {category} )\n\n\nExample Mutual Fund\n"
)
EQUITY = "Equity Scheme - Multi Cap Fund"
DEBT = "Debt Scheme - Short Duration Fund"
FUND = {18: "100.00", 21: "101.00", 22: "102.00", 23: "101.50", 24: "103.00"}
TODAY = date(2026, 12, 25)


def _day(d: int | date) -> date:
    return d if isinstance(d, date) else date(2026, 12, d)


def _report(navs: dict[int, dict], category: str = EQUITY, name: str = "Example Fund") -> bytes:
    lines = [
        f"{code};{name} {code};Direct Plan;GROWTH;INF{code:09d};;{nav};{_day(d):%d-%b-%Y}\n"
        for code, by_day in navs.items()
        for d, nav in by_day.items()
    ]
    return (HEADER.format(category=category) + "".join(lines)).encode()


class FakeAmfi:
    """A stand-in for AMFI: answers every download with ``reply`` and remembers the addresses asked for."""

    def __init__(self) -> None:
        self.reply = b""
        self.urls: list[str] = []

    def fetch(self, url: str) -> bytes:
        self.urls.append(url)
        return self.reply

    def periods(self) -> list[str]:
        return [u.split("?")[1] for u in self.urls]

    def catch_up(self, navs: dict[int, dict], today: date = TODAY, **kw: str) -> int:
        from pipeline import catch_up

        self.urls.clear()
        self.reply = _report(navs, **kw)
        return catch_up.run(today=today)


@pytest.fixture
def amfi(monkeypatch: pytest.MonkeyPatch) -> FakeAmfi:
    from pipeline import catch_up

    fake = FakeAmfi()
    monkeypatch.setattr(catch_up.fetch, "fetch", fake.fetch)
    monkeypatch.setattr(catch_up, "PAUSE_S", 0)
    return fake


def _already_loaded(navs: dict[int, dict], **kw: str) -> None:
    """The state before catch-up runs. The job name is not one that catch-up resumes from."""
    from pipeline import amfi as parser
    from pipeline import db
    from pipeline.load import load_parsed

    with db.connect() as conn:
        run_id = db.start_run(conn, "test_setup", "test")
        load_parsed(conn, run_id, parser.parse(_report(navs, **kw)), "history", TODAY, apply_hold_rule=False)
        db.finish_run(conn, run_id, "success")


def _stored(url: str, code: int = 101) -> dict[int, str]:
    rows = _rows(url, "SELECT nav_date, trim_scale(nav)::text FROM ts.nav WHERE scheme_code = %s", (code,))
    return {d.day: nav for d, nav in rows}


def _notes(url: str) -> str:
    return str(_scalar(url, "SELECT notes FROM raw.ingest_runs WHERE job = 'catch_up' ORDER BY run_id DESC LIMIT 1"))


def test_fills_held_nights_between_stored_dates_and_rerun_changes_nothing(fresh_db, amfi):  # noqa: F811
    _already_loaded({101: {d: FUND[d] for d in (18, 23, 24)}})
    assert amfi.catch_up({101: FUND}) == 0
    assert _stored(fresh_db) == {18: "100", 21: "101", 22: "102", 23: "101.5", 24: "103"}
    assert amfi.urls == [
        "https://portal.amfiindia.com/DownloadNAVHistoryReport_Po.aspx?frmdt=18-Dec-2026&todt=24-Dec-2026"
    ]
    run = _rows(
        fresh_db,
        """SELECT job, status, rows_loaded, rows_unchanged, window_start::text, window_end::text, bytes_gz IS NULL
             FROM raw.ingest_runs JOIN raw.files USING (run_id) ORDER BY run_id DESC LIMIT 1""",
    )[0]
    assert run == ("catch_up", "success", 2, 3, "2026-12-18", "2026-12-24", True)
    assert _scalar(fresh_db, "SELECT source FROM ts.nav WHERE nav_date = '2026-12-21'") == "history"
    assert "2026-12-21 Mon: stored 1 of 1" in _notes(fresh_db)

    before = _snapshot(fresh_db)
    assert amfi.catch_up({101: FUND}) == 0
    assert _snapshot(fresh_db) == before


def test_command_line_reads_the_seven_days_up_to_yesterday_in_ist(fresh_db, amfi, monkeypatch):  # noqa: F811
    from pipeline import catch_up

    monkeypatch.setattr(catch_up, "today_ist", lambda: TODAY)
    amfi.reply = _report({101: FUND})
    assert catch_up.main([]) == 0
    assert amfi.periods() == ["frmdt=18-Dec-2026&todt=24-Dec-2026"]
    assert len(_stored(fresh_db)) == 5


def test_after_an_outage_it_resumes_where_it_stopped(fresh_db, amfi):  # noqa: F811
    navs = {101: {date(2026, 11, 2) + timedelta(days=i): "100.00" for i in range(60)}}
    assert amfi.catch_up(navs, today=date(2026, 11, 9)) == 0
    assert amfi.catch_up(navs, today=date(2026, 12, 16)) == 0
    assert amfi.periods() == [
        "frmdt=03-Nov-2026&todt=17-Nov-2026",
        "frmdt=18-Nov-2026&todt=02-Dec-2026",
        "frmdt=03-Dec-2026&todt=15-Dec-2026",
    ]
    assert _scalar(fresh_db, "SELECT count(*) FROM ts.nav") == 44  # 2 November to 15 December, no gap
    assert amfi.catch_up(navs, today=date(2026, 12, 17)) == 0
    assert amfi.periods() == ["frmdt=10-Dec-2026&todt=16-Dec-2026"]  # back to normal


def test_first_run_starts_where_the_history_backfill_stopped(fresh_db, amfi):  # noqa: F811
    from pipeline import db

    with db.connect() as conn:
        run_id = db.start_run(conn, "history", "test", date(2026, 11, 18), date(2026, 12, 17))
        db.finish_run(conn, run_id, "success")
    amfi.catch_up({101: {**FUND, date(2027, 1, 5): "104.00", date(2027, 1, 19): "105.00"}}, today=date(2027, 1, 20))
    assert amfi.periods()[0].startswith("frmdt=12-Dec-2026")
    assert {21, 22} <= set(_stored(fresh_db))


def test_a_failed_run_is_not_counted_as_read(fresh_db, amfi):  # noqa: F811
    from pipeline.amfi import ParseError

    assert amfi.catch_up({101: FUND}) == 0
    with pytest.raises(ParseError, match="no NAV dated inside"):
        amfi.catch_up({}, today=TODAY + timedelta(days=5))
    assert _scalar(fresh_db, "SELECT status FROM raw.ingest_runs ORDER BY run_id DESC LIMIT 1") == "failed"
    amfi.catch_up({101: {28: "104.00"}}, today=TODAY + timedelta(days=6))
    assert amfi.periods() == ["frmdt=19-Dec-2026&todt=30-Dec-2026"]


def test_a_run_stopped_by_the_time_limit_is_recorded_as_failed(fresh_db, amfi, monkeypatch):  # noqa: F811
    from pipeline import catch_up

    monkeypatch.setattr(catch_up.fetch, "fetch", lambda url: os.kill(os.getpid(), signal.SIGTERM) or b"")
    before = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises(SystemExit) as stopped:
            catch_up.main([])
    finally:
        signal.signal(signal.SIGTERM, before)
    assert stopped.value.code == 143
    status, error = _rows(fresh_db, "SELECT status, error FROM raw.ingest_runs")[0]
    assert status == "failed"
    assert error.startswith("SystemExit: 143")


def test_gap_beyond_90_days_raises_the_alarm_once(fresh_db, amfi):  # noqa: F811
    navs = {101: {date(2026, 6, 1) + timedelta(days=i): "100.00" for i in range(220)}}
    amfi.catch_up(navs, today=date(2026, 6, 10))
    assert amfi.catch_up(navs, today=TODAY) == 3
    assert amfi.catch_up(navs, today=TODAY + timedelta(days=1)) == 0


def test_rows_outside_the_window_are_dropped(fresh_db, amfi):  # noqa: F811
    """Today's rows must not get past the hold rule of the daily file; an old stray must not stop the job."""
    amfi.catch_up({101: {1: "99.00", 23: "101.50", 24: "103.00", 25: "104.00"}})
    assert set(_stored(fresh_db)) == {23, 24}
    assert "dropped 1 rows dated 2026-12-25" in _notes(fresh_db)
    assert "dropped 1 rows dated 2026-12-01" in _notes(fresh_db)


def test_a_stored_nav_is_never_changed_only_reported(fresh_db, amfi):  # noqa: F811
    _already_loaded({101: FUND}, name="Daily Name")
    before = _snapshot(fresh_db)
    amfi.catch_up({101: {**FUND, 22: "102.3456"}}, name="History Name")
    assert _snapshot(fresh_db) == before  # NAVs, audit rows and scheme names
    assert "101 2026-12-22: stored 102, report 102.3456" in _notes(fresh_db)


def test_a_nav_a_person_rejected_is_not_loaded_later(fresh_db, amfi):  # noqa: F811
    """125 on the 22nd is held (+25%) and rejected. Once the 21st is filled in with 115 it would pass; it must not."""
    import psycopg

    _already_loaded({101: {18: "100.00", 22: "125.00"}})
    with psycopg.connect(fresh_db) as conn:
        conn.execute("UPDATE raw.quarantine SET resolution = 'real_error', resolved_at = now()")
        conn.execute("UPDATE raw.quarantine_item SET resolution = 'real_error', resolved_at = now()")
    amfi.catch_up({101: {18: "100.00", 21: "115.00", 22: "125.0000"}})
    assert set(_stored(fresh_db)) == {18, 21}
    notes = _notes(fresh_db)
    assert "already held, not offered again: 1" in notes
    assert "101 2026-12-22: 125.0000" in notes


def test_an_implausible_first_nav_stays_held(fresh_db, amfi):  # noqa: F811
    navs = {101: {21: "0.95", 22: "1.02", 23: "1.03"}}
    amfi.catch_up(navs)
    amfi.catch_up(navs)
    assert set(_stored(fresh_db)) == {22, 23}
    assert _scalar(fresh_db, "SELECT count(*) FROM raw.quarantine_item") == 1


def test_a_price_shift_inside_the_gap_is_held_and_named_in_the_notes(fresh_db, amfi):  # noqa: F811
    """METRICS.md 8.3.3 rule 2 holds a late row that agrees with the next NAV but not the previous one. The rule is the
    fund expert's (pipeline/QUESTIONS.md Q8); this job must not hide the result."""
    navs = {18: "100.00", 21: "92.00", 22: "92.10", 23: "92.20", 24: "92.30"}
    # The 23rd is held against the 18th, then the 24th confirms it: both are stored.
    _already_loaded({101: {d: navs[d] for d in (18, 23, 24)}}, category=DEBT)
    assert set(_stored(fresh_db)) == {18, 23, 24}
    for _ in range(2):
        amfi.catch_up({101: navs}, category=DEBT)
        notes = _notes(fresh_db)
        assert "in the report but not stored (held for review): 2" in notes
        assert "101 2026-12-21: 92.00" in notes


def test_an_incomplete_date_raises_the_alarm_once_as_it_leaves_the_window(fresh_db, amfi):  # noqa: F811
    navs = {code: {d: "100.00" for d in (14, 15, 16, 17, 18, 22, 23, 24, 28, 29)} for code in range(101, 111)}
    for code in range(101, 109):  # 8 of 10 funds on the 21st: AMFI's own report stays short
        navs[code][21] = "100.00"
    exits = {}
    for night in range(22, 31):
        until = {c: {d: v for d, v in by.items() if d < night} for c, by in navs.items()}
        exits[night] = amfi.catch_up(until, today=date(2026, 12, night))
    assert exits == {n: (3 if n == 28 else 0) for n in range(22, 31)}
    notes = _rows(fresh_db, "SELECT notes FROM raw.ingest_runs WHERE window_end = '2026-12-27'")[0][0]
    assert "2026-12-21 Mon: stored 8 of 8 in AMFI's report SHORT\n  INCOMPLETE" in notes


def test_a_date_mostly_held_by_the_row_checks_raises_the_alarm(fresh_db, amfi):  # noqa: F811
    _already_loaded({code: {18: "100.00"} for code in range(101, 111)})
    navs = {code: {d: "100.00" for d in (21, 22, 23, 24)} for code in range(101, 111)}
    for code in range(101, 104):  # 3 of 10 funds have an impossible NAV on the 21st
        navs[code][21] = "1000.00"
    assert amfi.catch_up(navs, today=date(2026, 12, 28)) == 3
    assert "2026-12-21 Mon: stored 7 of 10 in AMFI's report SHORT" in _notes(fresh_db)


def test_a_shortage_that_lasts_still_raises_the_alarm(fresh_db, amfi):  # noqa: F811
    """From the 14th on AMFI's report has 7 of 10 funds, every day: the report alone looks normal."""
    days = [date(2026, 11, 16) + timedelta(days=i) for i in range(44)]
    weekdays = [d for d in days if d.weekday() < 5]
    navs = {c: {d: "100.00" for d in weekdays if c <= 107 or d < date(2026, 12, 14)} for c in range(101, 111)}
    exits = {}
    for night in (d for d in days if d >= date(2026, 12, 14)):
        exits[night.day] = amfi.catch_up(navs, today=night)
    assert exits[18] == 0  # the 11th leaves: complete
    assert [exits[d] for d in (21, 22, 23, 24, 25)] == [3] * 5  # the 14th to the 18th leave, one a night


def test_a_nav_held_for_a_passing_reason_loads_once_the_reason_is_gone(fresh_db, amfi):  # noqa: F811
    amfi.catch_up({101: {23: "101.50"}, 102: {23: "20.00"}})
    amfi.reply = _report({101: {24: "103.00"}}) + b"101;Example Fund 101;Direct Plan;GROWTH;X;;104.00;24-Dec-2026\n"
    from pipeline import catch_up

    catch_up.run(today=TODAY)
    assert 24 not in _stored(fresh_db)  # two values for one date
    amfi.catch_up({101: {24: "103.00"}})
    assert _stored(fresh_db)[24] == "103"


def test_a_market_holiday_raises_no_alarm(fresh_db, amfi):  # noqa: F811
    navs = {code: {d: "100.00" for d in (22, 23, 24)} for code in range(101, 121)}
    navs[101][21] = "100.00"  # 1 of 20 funds: a holiday, as in METRICS.md 8.4
    assert amfi.catch_up(navs, today=date(2026, 12, 28)) == 0


def test_success_does_not_make_the_backfill_skip_the_window(fresh_db, amfi):  # noqa: F811
    from pipeline import db

    amfi.catch_up({101: FUND})
    with db.connect() as conn:
        assert db.covered_windows(conn, "history") == []


def test_it_is_not_stopped_by_the_hold_rule_and_the_daily_file_follows(fresh_db, amfi, tmp_path):  # noqa: F811
    """The nightly order: late NAVs first, then today's daily file. The report is a fifth of the usual size, which
    would hold a daily load."""
    from pipeline import ingest_daily

    days = [date(2026, 12, d) for d in (10, 11, 14, 15, 16, 17)]
    _already_loaded({code: {d: "100.00" for d in days} for code in range(101, 111)})
    amfi.catch_up({101: {24: "101.00"}, 102: {24: "101.00"}})
    assert 24 in _stored(fresh_db)
    daily = tmp_path / "NAVAll.txt"
    daily.write_text(
        "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date\n\n"
        f"Open Ended Schemes ( {EQUITY} )\n\nExample Mutual Fund\n\n"
        + "".join(f"{c};INF{c:09d};-;Example Fund {c};102.00;25-Dec-2026\n" for c in range(101, 111)),
        encoding="utf-8",
    )
    assert ingest_daily.run(file_path=daily, today=TODAY) == 0
    assert _stored(fresh_db)[25] == "102"
