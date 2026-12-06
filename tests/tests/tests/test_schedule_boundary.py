import unittest
from datetime import datetime, timedelta, timezone

from campusspot.conflict_check import ConflictCheckTool, InMemoryScheduleSource, ScheduleSlot, ToolParams


TZ_YEKAT = timezone(timedelta(hours=5))


def dt(hour: int) -> datetime:
    return datetime(2026, 11, 20, hour, 0, tzinfo=TZ_YEKAT)


class ScheduleBoundaryTests(unittest.TestCase):
    def test_intervals_touching_lesson_boundaries_do_not_conflict(self) -> None:
        schedule = InMemoryScheduleSource(
            [
                ScheduleSlot(
                    space_id="ROOM-204",
                    start_time=dt(10),
                    end_time=dt(11),
                )
            ]
        )
        tool = ConflictCheckTool(schedule_source=schedule)

        cases = (
            ("starts_when_lesson_ends", dt(11), dt(12)),
            ("ends_when_lesson_starts", dt(9), dt(10)),
        )

        for label, start_time, end_time in cases:
            with self.subTest(case=label):
                params = ToolParams(
                    job_id=f"job-{label}",
                    user_id="user-1",
                    role="teacher",
                    space_id="ROOM-204",
                    space_category="classroom",
                    start_time=start_time,
                    end_time=end_time,
                )

                result = tool.execute(params)

                self.assertTrue(result.passed)
                self.assertIsNone(result.error_code)
