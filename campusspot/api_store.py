"""SQLite transaction for one synchronous booking attempt, including its response."""
from contextlib import closing, contextmanager
from datetime import datetime
import json
from pathlib import Path
import sqlite3

from .conflict_check import BookingSlot
from .storage.migrations import apply_migrations_to_path


API_MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations" / "http"


def migrate_booking_store(path: str | Path) -> list[str]:
    return apply_migrations_to_path(path, migrations_dir=API_MIGRATIONS_DIR)


class BookingTransaction:
    def __init__(self, connection):
        self.connection = connection

    def previous(self, user_id, key):
        return self.connection.execute(
            "SELECT * FROM api_bookings WHERE user_id=? AND request_key=?", (user_id, key)
        ).fetchone()

    def count_active_by_user(self, user_id, *, exclude_job_id):
        return self.connection.execute(
            """SELECT COUNT(*) FROM api_bookings WHERE user_id=? AND job_id!=?
               AND status IN ('REQUESTED','CONFIRMED')""", (user_id, exclude_job_id)
        ).fetchone()[0]

    def get_bookings_for_space(self, space_id):
        rows = self.connection.execute(
            """SELECT * FROM api_bookings WHERE space_id=? AND status IN ('CONFIRMED','USED')""",
            (space_id,)
        )
        return [BookingSlot(job_id=r["job_id"], space_id=space_id, status=r["status"],
                            start_time=datetime.fromisoformat(r["start_time"]),
                            end_time=datetime.fromisoformat(r["end_time"])) for r in rows]

    def save(self, job, key, fingerprint, response):
        p = job.params
        checks = [{"tool": item.tool_name, "passed": item.passed,
                   "code": item.error_code} for item in job.history]
        self.connection.execute(
            """INSERT INTO api_bookings(job_id,user_id,request_key,fingerprint,space_id,
                   start_time,end_time,status,checks,response_status,response_body)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (job.job_id, p.user_id, key, fingerprint, p.space_id, p.start_time.isoformat(),
             p.end_time.isoformat(), job.status, json.dumps(checks), response[0],
             json.dumps(response[1]))
        )


class BookingStore:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            yield BookingTransaction(conn)

    def owned(self, user_id, job_id):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute("SELECT * FROM api_bookings WHERE user_id=? AND job_id=?",
                                (user_id, job_id)).fetchone()
