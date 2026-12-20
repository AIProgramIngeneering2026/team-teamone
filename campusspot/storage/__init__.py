"""Слой постоянного хранения, SQL-миграций и идемпотентности CampusSpot."""

from .migrations import (
    DEFAULT_MIGRATIONS_DIR,
    apply_migrations,
    apply_migrations_to_path,
    get_applied_migrations,
)
from .repository import (
    IdempotencyRecord,
    JobRepository,
    SpaceRecord,
    SqliteBookingService,
    SqliteJobRepository,
    compute_payload_hash,
)

__all__ = [
    "DEFAULT_MIGRATIONS_DIR",
    "IdempotencyRecord",
    "JobRepository",
    "SpaceRecord",
    "SqliteBookingService",
    "SqliteJobRepository",
    "apply_migrations",
    "apply_migrations_to_path",
    "compute_payload_hash",
    "get_applied_migrations",
    "migrate_database",
    "open_repository",
]


def is_postgres(database):
    return str(database).startswith(("postgresql://", "postgres://"))


def open_repository(database):
    if is_postgres(database):
        from .postgres import PostgresJobRepository
        return PostgresJobRepository(database)
    return SqliteJobRepository(database)


def migrate_database(database):
    if is_postgres(database):
        from .postgres import migrate
        return migrate(database)
    return apply_migrations_to_path(database)
