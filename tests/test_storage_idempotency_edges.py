import tempfile
import unittest
from pathlib import Path

from campusspot.dispatcher import PayloadMismatch
from campusspot.storage import (
    IdempotencyRecord,
    SqliteJobRepository,
    apply_migrations_to_path,
)


class IdempotencyMismatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "campusspot.db"
        apply_migrations_to_path(self.db_path)
        self.repo = SqliteJobRepository(self.db_path)
        self.repo.save_idempotency_record(
            IdempotencyRecord(
                user_id="user-1",
                idempotency_key="req-edge-1",
                operation="create_job",
                target_resource_id="job-1",
                payload_hash="same-payload-hash",
                job_id="job-1",
                response_status=201,
                response_body={"job_id": "job-1", "status": "CONFIRMED"},
            )
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_same_key_rejects_different_operation_or_target_resource(self) -> None:
        mismatches = (
            ("extend_job", "job-1"),
            ("create_job", "job-2"),
        )

        for operation, target_resource_id in mismatches:
            with self.subTest(
                operation=operation,
                target_resource_id=target_resource_id,
            ):
                action_calls = []

                def action():
                    action_calls.append("called")
                    return "job-2", 201, {"job_id": "job-2"}

                with self.assertRaises(PayloadMismatch) as caught:
                    self.repo.execute_idempotent(
                        user_id="user-1",
                        idempotency_key="req-edge-1",
                        operation=operation,
                        payload_hash="same-payload-hash",
                        target_resource_id=target_resource_id,
                        action=action,
                    )

                self.assertEqual(
                    caught.exception.code,
                    "IDEMPOTENCY_KEY_PAYLOAD_MISMATCH",
                )
                self.assertEqual(action_calls, [])
                saved = self.repo.get_idempotency_record("user-1", "req-edge-1")
                self.assertIsNotNone(saved)
                assert saved is not None
                self.assertEqual(saved.operation, "create_job")
                self.assertEqual(saved.target_resource_id, "job-1")
                self.assertEqual(saved.response_status, 201)
                self.assertEqual(saved.response_body["job_id"], "job-1")
