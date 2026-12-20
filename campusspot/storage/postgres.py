"""Драйвер PostgreSQL и версионированные миграции CampusSpot."""
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

from .migrations import DEFAULT_MIGRATIONS_DIR
from .repository import SqlJobRepository

MIGRATIONS = DEFAULT_MIGRATIONS_DIR / "postgres"


def connect(url):
    return psycopg.connect(url, connect_timeout=2, options="-c statement_timeout=10000",
                           client_encoding="utf8", row_factory=dict_row)


def migrate(url):
    applied = []
    with connect(url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(714001)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        known = {row["version"] for row in conn.execute("SELECT version FROM schema_migrations")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name not in known:
                conn.execute(path.read_text(encoding="utf8"))
                conn.execute("INSERT INTO schema_migrations(version) VALUES (%s)", (path.name,))
                applied.append(path.name)
    return applied


class _Connection:
    """В статических запросах репозитория все знаки ? обозначают параметры."""

    def __init__(self, conn):
        self.conn = conn

    def execute(self, query, params=()):
        return self.conn.execute(query.replace("?", "%s"), params)


class PostgresJobRepository(SqlJobRepository):
    def __init__(self, url):
        super().__init__()
        self._url = url

    def is_ready(self) -> bool:
        try:
            with connect(self._url) as conn:
                conn.execute("SET LOCAL statement_timeout = '1s'")
                if conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] != "off":
                    return False
                self._check_schema(conn)
            return True
        except psycopg.Error:
            return False

    @contextmanager
    def _transaction(self, write=False):
        active = getattr(self._local, "conn", None)
        if active is not None:
            if write and not self._local.in_write_tx:
                raise RuntimeError("Нельзя открыть транзакцию записи внутри транзакции чтения")
            yield active
            return

        with connect(self._url) as conn:
            if write:
                # Как BEGIN IMMEDIATE в SQLite: сериализуем записи до проверки
                # ключа, лимитов и пересечения слотов. Обычные SELECT не блокируются.
                conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                conn.execute("LOCK TABLE jobs IN SHARE ROW EXCLUSIVE MODE")
            else:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            self._local.conn = _Connection(conn)
            self._local.in_write_tx = write
            try:
                yield self._local.conn
            finally:
                self._local.conn = None
                self._local.in_write_tx = False

    def _write_transaction(self):
        return self._transaction(write=True)

    _connect = _read_transaction = _transaction
