"""Однократный перенос снимка SQLite в новую БД PostgreSQL."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3

from psycopg import sql

from .postgres import connect, migrate


def transfer(source: Path, url: str):
    counts = {}
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as old:
        old.execute("BEGIN")
        migrate(url)
        with connect(url) as new:
            new.execute("LOCK TABLE jobs, spaces, job_check_history, idempotency_keys, "
                        "job_proposals, proposal_decisions IN EXCLUSIVE MODE")
            if new.execute("SELECT 1 FROM jobs UNION ALL SELECT 1 FROM idempotency_keys LIMIT 1").fetchone():
                raise ValueError("Для переноса нужна пустая целевая БД")

            tables = ["spaces", "jobs", "job_check_history", "idempotency_keys"]
            # Снимки до миграции 003 ещё не содержат предложений.
            if old.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_proposals'").fetchone():
                tables.extend(["job_proposals", "proposal_decisions"])
            for table in tables:
                rows = old.execute(f"SELECT * FROM {table}")
                columns = [field[0] for field in rows.description]
                insert = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    sql.Identifier(table),
                    sql.SQL(", ").join(map(sql.Identifier, columns)),
                    sql.SQL(", ").join(sql.Placeholder() for _ in columns),
                )
                if table == "spaces":
                    # Совпадение допустимо только для идентичной строки из seed.
                    insert += sql.SQL(" ON CONFLICT (space_id) DO NOTHING")
                counts[table] = 0
                for row in rows:
                    if not new.execute(insert, row).rowcount:
                        saved = new.execute("SELECT * FROM spaces WHERE space_id = %s",
                                            (row[columns.index("space_id")],)).fetchone()
                        if saved != dict(zip(columns, row)):
                            raise ValueError("Конфликт каталога помещений")
                    counts[table] += 1
            new.execute("""
                SELECT setval(pg_get_serial_sequence('job_check_history', 'id'),
                              COALESCE(max(id), 0) + 1, false) FROM job_check_history
            """)
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    print(transfer(args.source, os.environ["DATABASE_URL"]))
