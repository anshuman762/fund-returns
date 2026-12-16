"""scripts/migrate.py on a real PostgreSQL database: each file is all-or-nothing, and files that manage their own
transaction are refused before anything runs.

Skipped when DATABASE_URL is not set. Each test creates an empty, uniquely named database on the same server, runs
migrate.py with --dir pointing at a temporary folder of SQL files, and drops the database at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL is not set")

psycopg = pytest.importorskip("psycopg")
from psycopg import sql  # noqa: E402
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
MIGRATE = ROOT / "scripts" / "migrate.py"


def _with_db(url: str, dbname: str) -> str:
    params = conninfo_to_dict(url)
    params["dbname"] = dbname
    return make_conninfo(**params)


@pytest.fixture
def empty_db() -> Iterator[str]:
    base = os.environ["DATABASE_URL"]
    admin = _with_db(base, "postgres")
    name = f"fr_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield _with_db(base, name)
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _migrate(url: str, folder: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DATABASE_URL": url}
    return subprocess.run(
        [sys.executable, str(MIGRATE), "--dir", str(folder), *extra], env=env, capture_output=True, text=True
    )


def _folder(tmp_path: Path, files: dict[str, str]) -> Path:
    folder = tmp_path / "migrations"
    folder.mkdir()
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    return folder


def _exists(url: str, relation: str) -> bool:
    with psycopg.connect(url) as conn:
        return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (relation,)).fetchone()[0]


def _versions(url: str) -> set[str]:
    if not _exists(url, "raw.schema_migrations"):
        return set()
    with psycopg.connect(url) as conn:
        return {r[0] for r in conn.execute("SELECT version FROM raw.schema_migrations")}


def _user_tables(url: str) -> set[str]:
    with psycopg.connect(url) as conn:
        rows = conn.execute(
            """SELECT table_schema || '.' || table_name FROM information_schema.tables
                WHERE table_schema NOT IN ('pg_catalog', 'information_schema')"""
        ).fetchall()
    return {r[0] for r in rows}


# --- (a) a file that fails halfway leaves nothing behind ------------------------------------------------------


def test_migration_failing_halfway_leaves_nothing_and_records_no_version(empty_db, tmp_path):
    folder = _folder(
        tmp_path,
        {
            "001_good.sql": "CREATE TABLE public.good_one (id integer PRIMARY KEY);\n",
            "002_half.sql": (
                "CREATE TABLE public.half_done (id integer);\n"
                "INSERT INTO public.half_done VALUES (1);\n"
                "SELECT * FROM public.no_such_table;\n"
                "CREATE TABLE public.never_reached (id integer);\n"
            ),
            "003_after.sql": "CREATE TABLE public.after_failure (id integer);\n",
        },
    )
    done = _migrate(empty_db, folder)
    assert done.returncode == 1, done.stdout + done.stderr
    assert _exists(empty_db, "public.good_one")  # the earlier file committed on its own
    assert not _exists(empty_db, "public.half_done")
    assert not _exists(empty_db, "public.never_reached")
    assert not _exists(empty_db, "public.after_failure")  # later files are not run
    assert _versions(empty_db) == {"001"}


def test_failed_file_can_be_fixed_and_rerun(empty_db, tmp_path):
    folder = _folder(tmp_path, {"001_half.sql": "CREATE TABLE public.t1 (id integer);\nSELECT 1/0;\n"})
    assert _migrate(empty_db, folder).returncode == 1
    assert not _exists(empty_db, "public.t1")
    (folder / "001_half.sql").write_text("CREATE TABLE public.t1 (id integer);\n", encoding="utf-8")
    done = _migrate(empty_db, folder)
    assert done.returncode == 0, done.stdout + done.stderr
    assert _exists(empty_db, "public.t1")
    assert _versions(empty_db) == {"001"}


# --- (b) a file with its own transaction statements is refused before anything runs ---------------------------


@pytest.mark.parametrize(
    "txn_sql",
    [
        "BEGIN;\nCREATE TABLE public.t2 (id integer);\nCOMMIT;\n",
        "begin;\nCREATE TABLE public.t2 (id integer);\nend;\n",
        "START TRANSACTION;\nCREATE TABLE public.t2 (id integer);\n",
        "BEGIN TRANSACTION ISOLATION LEVEL SERIALIZABLE;\nCREATE TABLE public.t2 (id integer);\n",
        "CREATE TABLE public.t2 (id integer);\nCOMMIT;\n",
        "CREATE TABLE public.t2 (id integer);\nROLLBACK;\n",
        "CREATE TABLE public.t2 (id integer);\nABORT;\n",
        "CREATE TABLE public.t2 (id integer);\n  commit\n",  # last statement without a semicolon
    ],
)
def test_file_with_transaction_statement_is_refused_and_nothing_runs(empty_db, tmp_path, txn_sql):
    folder = _folder(
        tmp_path,
        {
            "001_first.sql": "CREATE TABLE public.t1 (id integer);\n",
            "002_txn.sql": txn_sql,
        },
    )
    before = _user_tables(empty_db)

    dry = _migrate(empty_db, folder, "--dry-run")
    assert dry.returncode == 2, dry.stdout + dry.stderr
    assert "002_txn.sql" in dry.stderr

    done = _migrate(empty_db, folder)
    assert done.returncode == 2, done.stdout + done.stderr
    assert "002_txn.sql" in done.stderr
    assert not _exists(empty_db, "public.t1")  # the earlier file in the same run was not applied either
    assert not _exists(empty_db, "public.t2")
    assert _versions(empty_db) == set()
    assert _user_tables(empty_db) == before


def test_repo_migrations_pass_the_transaction_check(empty_db):
    dry = _migrate(empty_db, ROOT / "db", "--dry-run")
    assert dry.returncode == 0, dry.stdout + dry.stderr
    done = _migrate(empty_db, ROOT / "db")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "001" in _versions(empty_db)


# --- (c) BEGIN inside a DO block, function body, comment or string is not a transaction statement -------------


ACCEPTED = {
    "001_do_block.sql": ("DO $$\nBEGIN\n  CREATE TABLE public.from_do (id integer);\nEND\n$$;\n"),
    "002_tagged_do.sql": (
        "DO $body$\nBEGIN\n  IF true THEN\n    CREATE TABLE public.from_tagged_do (id integer);\n  END IF;\n"
        "END\n$body$ LANGUAGE plpgsql;\n"
    ),
    "003_function.sql": (
        "CREATE FUNCTION public.f_begin() RETURNS integer AS $fn$\nBEGIN\n  RETURN 1;\nEND;\n$fn$ LANGUAGE plpgsql;\n"
    ),
    "004_comments.sql": (
        "-- BEGIN;\n/* COMMIT;\n   /* nested: ROLLBACK; */ END; */\nCREATE TABLE public.after_comments (id integer);\n"
        "-- COMMIT;\n"
    ),
    "005_strings.sql": (
        "CREATE TABLE public.notes (txt text);\n"
        "INSERT INTO public.notes VALUES ('BEGIN; COMMIT;'), (E'it\\'s; END;');\n"
        'CREATE TABLE public."begin" (id integer);\n'
    ),
    "006_savepoint.sql": (
        "SAVEPOINT s1;\nCREATE TABLE public.rolled_back (id integer);\nROLLBACK TO SAVEPOINT s1;\n"
        "SAVEPOINT s2;\nCREATE TABLE public.also_rolled_back (id integer);\nROLLBACK TO s2;\n"
        "CREATE TABLE public.kept (id integer);\n"
    ),
}


def test_begin_inside_do_block_comment_or_string_is_accepted(empty_db, tmp_path):
    folder = _folder(tmp_path, ACCEPTED)
    done = _migrate(empty_db, folder)
    assert done.returncode == 0, done.stdout + done.stderr
    for rel in (
        "public.from_do",
        "public.from_tagged_do",
        "public.after_comments",
        "public.notes",
        'public."begin"',
        "public.kept",
    ):
        assert _exists(empty_db, rel), rel
    assert not _exists(empty_db, "public.rolled_back")
    assert not _exists(empty_db, "public.also_rolled_back")
    with psycopg.connect(empty_db) as conn:
        assert conn.execute("SELECT public.f_begin()").fetchone()[0] == 1
        notes = {r[0] for r in conn.execute("SELECT txt FROM public.notes")}
    assert notes == {"BEGIN; COMMIT;", "it's; END;"}
    assert _versions(empty_db) == {"001", "002", "003", "004", "005", "006"}
