import sqlite3
import tempfile
import unittest
from pathlib import Path

from campusspot.storage import apply_migrations_to_path, get_applied_migrations


class MigrationRollbackTests(unittest.TestCase):
    def test_failed_migration_rolls_back_and_can_be_retried(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            db_path = root / "empty.db"
            migrations_dir = root / "migrations"
            migrations_dir.mkdir()
            migration = migrations_dir / "001_create_example.sql"
            migration.write_text(
                "CREATE TABLE example (id INTEGER PRIMARY KEY);\n"
                "INSERT INTO missing_table (id) VALUES (1);\n",
                encoding="utf-8",
            )

            with self.assertRaises(sqlite3.OperationalError):
                apply_migrations_to_path(db_path, migrations_dir=migrations_dir)

            conn = sqlite3.connect(str(db_path))
            try:
                table = conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'example'"
                ).fetchone()
                self.assertIsNone(table)
                self.assertEqual(get_applied_migrations(conn), [])
            finally:
                conn.close()

            migration.write_text(
                "CREATE TABLE example (id INTEGER PRIMARY KEY);\n",
                encoding="utf-8",
            )

            self.assertEqual(
                apply_migrations_to_path(db_path, migrations_dir=migrations_dir),
                ["001_create_example.sql"],
            )
            self.assertEqual(
                apply_migrations_to_path(db_path, migrations_dir=migrations_dir),
                [],
            )

            conn = sqlite3.connect(str(db_path))
            try:
                table = conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'example'"
                ).fetchone()
                self.assertIsNotNone(table)
                self.assertEqual(
                    get_applied_migrations(conn),
                    ["001_create_example.sql"],
                )
            finally:
                conn.close()
