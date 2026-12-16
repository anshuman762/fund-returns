"""Apply numbered SQL migrations (db/NNN_short_name.sql) to the database in DATABASE_URL.

Each file runs in its own transaction. A file that succeeds is recorded in raw.schema_migrations
and is skipped on later runs. A file that fails is rolled back and the run stops there.

This script only reads migration files. It never edits, renames or deletes them.

Usage:
    python scripts/migrate.py                    # apply everything that has not run yet
    python scripts/migrate.py --until db/003     # apply pending files up to and including db/003
    python scripts/migrate.py --dry-run          # list what would run, change nothing
    python scripts/migrate.py --dir /tmp/sqldir  # use another folder of migrations (for testing)
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import psycopg

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIR = REPO_ROOT / "db"
FILE_PATTERN = re.compile(r"^(\d{3})_[A-Za-z0-9_]+\.sql$")
UNTIL_PATTERN = re.compile(r"^(?:.*/)?(\d{3})(?:_[A-Za-z0-9_]+)?(?:\.sql)?$")

BOOTSTRAP_SQL = """
CREATE SCHEMA IF NOT EXISTS raw;
CREATE TABLE IF NOT EXISTS raw.schema_migrations (
    version    text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);
"""


@dataclass(frozen=True)
class Migration:
    version: str
    path: Path


def find_migrations(folder: Path) -> list[Migration]:
    """Return the numbered migration files in `folder`, sorted by version. Fails on duplicate numbers."""
    if not folder.is_dir():
        raise SystemExit(f"Migration folder not found: {folder}")
    found: dict[str, Migration] = {}
    for path in sorted(folder.iterdir()):
        match = FILE_PATTERN.match(path.name)
        if not match or not path.is_file():
            continue
        version = match.group(1)
        if version in found:
            raise SystemExit(
                f"Two migration files share number {version}: {found[version].path.name} and {path.name}. "
                "Each number must be used once. Stopping without changing anything."
            )
        found[version] = Migration(version, path)
    return [found[v] for v in sorted(found)]


def parse_until(value: str) -> str:
    """Turn 'db/003', '003' or 'db/003_init.sql' into '003'."""
    match = UNTIL_PATTERN.match(value.strip())
    if not match:
        raise SystemExit(f"--until must look like db/NNN (for example db/003). Got: {value!r}")
    return match.group(1)


def applied_versions(conn: psycopg.Connection) -> set[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('raw.schema_migrations')")
        row = cur.fetchone()
        if row is None or row[0] is None:
            return set()
        cur.execute("SELECT version FROM raw.schema_migrations")
        return {r[0] for r in cur.fetchall()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply numbered SQL migrations in order.")
    parser.add_argument("--until", help="stop after this file, for example db/003 (the file must exist)")
    parser.add_argument("--dry-run", action="store_true", help="list the files that would run and change nothing")
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR, help=f"migration folder (default: {DEFAULT_DIR})")
    args = parser.parse_args(argv)

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set. Set it to the database you want to migrate.", file=sys.stderr)
        return 2

    migrations = find_migrations(args.dir)
    if not migrations:
        print(f"No migration files found in {args.dir}. Nothing to do.")
        return 0

    if args.until:
        stop_at = parse_until(args.until)
        if stop_at not in {m.version for m in migrations}:
            print(
                f"There is no migration file numbered {stop_at} in {args.dir}. Refusing to run anything.",
                file=sys.stderr,
            )
            return 2
        migrations = [m for m in migrations if m.version <= stop_at]

    with psycopg.connect(url) as conn:
        done = applied_versions(conn)
        conn.rollback()  # end the read-only transaction opened above
        pending = [m for m in migrations if m.version not in done]
        skipped = len(migrations) - len(pending)

        if skipped:
            print(f"{skipped} migration(s) already applied, skipping them.")
        if not pending:
            print("The database is up to date. Nothing to run.")
            return 0

        if args.dry_run:
            print("Dry run. These files would run, in this order:")
            for m in pending:
                print(f"  {m.path.name}")
            print("Nothing was changed.")
            return 0

        with conn.cursor() as cur:
            cur.execute(BOOTSTRAP_SQL)
        conn.commit()

        for m in pending:
            sql = m.path.read_text(encoding="utf-8")
            print(f"Applying {m.path.name} ...", flush=True)
            try:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(sql)
                        # The file may record its own version; tolerate that.
                        cur.execute(
                            "INSERT INTO raw.schema_migrations (version) VALUES (%s) ON CONFLICT (version) DO NOTHING",
                            (m.version,),
                        )
            except psycopg.Error as exc:
                print(f"FAILED: {m.path.name} was rolled back. Nothing from this file was kept.", file=sys.stderr)
                print(f"Database said: {exc}", file=sys.stderr)
                print("Later files were not run. Fix the problem and run this script again.", file=sys.stderr)
                return 1
            print(f"Applied {m.path.name}.")

    print(f"Done. Applied {len(pending)} migration(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
