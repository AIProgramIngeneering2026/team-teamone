import unittest
from datetime import datetime, timedelta, timezone

from campusspot.job import Job
from campusspot.tool_contract import ToolParams, ToolResult


START = datetime(2026, 11, 23, 10, tzinfo=timezone.utc)
PARAMS = ToolParams(
    job_id="job-time-validation",
    user_id="owner",
    role="student",
    space_id="cw-1",
    space_category="coworking",
    start_time=START,
    end_time=START + timedelta(hours=1),
)
REQUIRED_CHECKS = ("access_rights", "limit_check", "conflict_check")
PASSED = tuple(ToolResult(True, name) for name in REQUIRED_CHECKS)


class JobTimeValidationTests(unittest.TestCase):
    def test_used_and_expired_require_timezone_aware_now(self):
        naive_now = datetime(2026, 11, 23, 10, 1)

        for status, now in (
            ("USED", None),
            ("USED", naive_now),
            ("EXPIRED", None),
            ("EXPIRED", naive_now),
        ):
            with self.subTest(status=status, now=now):
                job = Job(PARAMS, required_checks=REQUIRED_CHECKS)
                job.transition("CONFIRMED", checks=PASSED)

                with self.assertRaises(ValueError):
                    job.transition(status, now=now)

                self.assertEqual(job.status, "CONFIRMED")
                self.assertEqual(job.history, PASSED)
