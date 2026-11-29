from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest

from campusspot.dispatcher import PayloadMismatch
from campusspot.job import InvalidStateTransition, Job
from campusspot.storage import (
    IdempotencyRecord,
    SqliteBookingService,
    SqliteJobRepository,
    apply_migrations_to_path,
    compute_payload_hash,
    get_applied_migrations,
)
from campusspot.tool_contract import ToolParams, ToolResult


TZ_YEKAT = timezone(timedelta(hours=5))


class FixedClock:
    def __init__(self, current: datetime) -> None:
        self._current = current

    def now(self) -> datetime:
        return self._current


class ScheduleUnavailableError(RuntimeError):
    code = "EXTERNAL_SCHEDULE_UNAVAILABLE"


class FlakyScheduleSource:
    """Падает с временной ошибкой 503 на первом вызове и возвращает пустое расписание далее."""

    def __init__(self, fail_times: int = 1) -> None:
        self._remaining_failures = fail_times
        self.calls = 0

    def get_slots_for_space(self, space_id: str):
        self.calls += 1
        if self._remaining_failures > 0:
            self._remaining_failures -= 1
            raise ScheduleUnavailableError("Сервис расписания временно недоступен")
        return []


def dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 26, hour, minute, tzinfo=TZ_YEKAT)


def make_fields(
    *,
    job_id: str = "job-1",
    user_id: str = "user-1",
    role: str = "student",
    space_id: str = "CW-10",
    space_category: str = "coworking",
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> dict[str, object]:
    return {
        "job_id": job_id,
        "user_id": user_id,
        "role": role,
        "space_id": space_id,
        "space_category": space_category,
        "start_time": start_time or dt(14, 0),
        "end_time": end_time or dt(16, 0),
    }


def build_job_http_response(job: Job) -> tuple[int, dict[str, object]]:
    if job.status == "CONFIRMED":
        return (
            201,
            {
                "job_id": job.job_id,
                "space_id": job.params.space_id,
                "start_time": job.params.start_time.isoformat(),
                "end_time": job.params.end_time.isoformat(),
                "status": job.status,
            },
        )
    last_code = job.history[-1].error_code if job.history else "INTERNAL_ERROR"
    return (
        409,
        {
            "code": last_code,
            "message": "Операция отклонена",
            "job_id": job.job_id,
        },
    )


class SqliteStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "campusspot.db"
        apply_migrations_to_path(self.db_path)
        self.clock = FixedClock(dt(12, 0))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_migrations_apply_to_empty_db_and_are_idempotent(self) -> None:
        fresh_db = Path(self._tmp.name) / "empty.db"

        first_run = apply_migrations_to_path(fresh_db)
        self.assertEqual(first_run, ["001_initial_schema.sql", "002_seed_spaces.sql"])

        # Создаём запись и убеждаемся, что повторный прогон миграций её сохраняет
        service = SqliteBookingService(fresh_db, self.clock)
        created = service.create(make_fields(job_id="job-mig-1"))
        self.assertEqual(created.status, "CONFIRMED")

        second_run = apply_migrations_to_path(fresh_db)
        self.assertEqual(second_run, [])

        conn = sqlite3.connect(str(fresh_db))
        try:
            self.assertEqual(
                get_applied_migrations(conn),
                ["001_initial_schema.sql", "002_seed_spaces.sql"],
            )
        finally:
            conn.close()

        reloaded = SqliteJobRepository(fresh_db).get("job-mig-1")
        self.assertIsNotNone(reloaded)
        assert reloaded is not None
        self.assertEqual(reloaded.status, "CONFIRMED")
        self.assertGreaterEqual(len(SqliteJobRepository(fresh_db).list_spaces()), 1)

    def test_confirmed_job_and_history_survive_restart(self) -> None:
        service = SqliteBookingService(self.db_path, self.clock)
        created = service.create(make_fields(job_id="job-restart-1"))
        self.assertEqual(created.status, "CONFIRMED")
        self.assertEqual(
            [check.tool_name for check in created.history],
            ["access_rights", "limit_check", "conflict_check"],
        )

        # Имитируем перезапуск сервиса: открываем абсолютно новый экземпляр репозитория
        restarted_repo = SqliteJobRepository(self.db_path)
        reloaded = restarted_repo.get("job-restart-1")
        self.assertIsNotNone(reloaded)
        assert reloaded is not None
        self.assertEqual(reloaded.status, "CONFIRMED")
        self.assertEqual(reloaded.params.space_id, "CW-10")
        self.assertEqual(reloaded.params.start_time, dt(14, 0))
        self.assertEqual(reloaded.params.end_time, dt(16, 0))
        self.assertEqual(len(reloaded.history), 3)
        self.assertTrue(all(check.passed for check in reloaded.history))

        upcoming = restarted_repo.list_upcoming_by_user("user-1", dt(12, 0))
        self.assertEqual([job.job_id for job in upcoming], ["job-restart-1"])

    def test_get_for_user_enforces_owner_and_reads_space_catalog(self) -> None:
        repo = SqliteJobRepository(self.db_path)
        space = repo.get_space("CW-10")
        self.assertIsNotNone(space)
        assert space is not None
        self.assertEqual(space.category, "coworking")

        service = SqliteBookingService(self.db_path, self.clock)
        service.create(make_fields(job_id="job-owned-1", user_id="user-1", space_id=space.space_id))

        restarted = SqliteJobRepository(self.db_path)
        owned = restarted.get_for_user("job-owned-1", "user-1")
        self.assertIsNotNone(owned)
        assert owned is not None
        self.assertEqual(owned.status, "CONFIRMED")
        self.assertEqual(len(owned.history), 3)

        # Чужой пользователь и несуществующий id дают одинаковый None (-> 404 JOB_NOT_FOUND)
        self.assertIsNone(restarted.get_for_user("job-owned-1", "user-2"))
        self.assertIsNone(restarted.get_for_user("job-missing", "user-1"))

    def test_cancelled_job_failure_details_survive_restart(self) -> None:
        service = SqliteBookingService(self.db_path, self.clock)
        # Студент пытается забронировать лабораторию -> ACCESS_DENIED -> CANCELLED
        rejected = service.create(
            make_fields(
                job_id="job-denied",
                role="student",
                space_id="LAB-01",
                space_category="lab",
            )
        )
        self.assertEqual(rejected.status, "CANCELLED")

        reloaded = SqliteJobRepository(self.db_path).get("job-denied")
        self.assertIsNotNone(reloaded)
        assert reloaded is not None
        self.assertEqual(reloaded.status, "CANCELLED")
        self.assertEqual(len(reloaded.history), 1)
        self.assertEqual(reloaded.history[0].error_code, "ACCESS_DENIED")
        self.assertEqual(reloaded.history[0].details["space_category"], "lab")

    def test_status_update_and_history_write_rollback_together_on_error(self) -> None:
        repo = SqliteJobRepository(self.db_path)
        params = ToolParams(
            job_id="job-atomic-1",
            user_id="user-1",
            role="student",
            space_id="CW-10",
            space_category="coworking",
            start_time=dt(14, 0),
            end_time=dt(16, 0),
            extra={"operation": "create"},
        )
        job = repo.get_or_create(params)
        self.assertEqual(job.status, "REQUESTED")

        # Сбой на второй записи истории (seq = 1): к этому моменту UPDATE jobs и вставка seq = 0
        # уже выполнены внутри транзакции и обязаны откатиться целиком.
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                """
                CREATE TRIGGER fail_history_insert
                BEFORE INSERT ON job_check_history
                WHEN NEW.seq = 1
                BEGIN
                    SELECT RAISE(ABORT, 'simulated history write failure');
                END
                """
            )
            conn.commit()
        finally:
            conn.close()

        valid_checks = (
            ToolResult(True, "access_rights"),
            ToolResult(True, "limit_check"),
            ToolResult(True, "conflict_check"),
        )
        with self.assertRaisesRegex(
            sqlite3.IntegrityError, "simulated history write failure"
        ):
            job.transition("CONFIRMED", checks=valid_checks)

        # Проверяем, что откат вернул и статус в БД, и всю историю (включая seq = 0)
        self.assertEqual(job.status, "REQUESTED")
        reloaded = SqliteJobRepository(self.db_path).get("job-atomic-1")
        assert reloaded is not None
        self.assertEqual(reloaded.status, "REQUESTED")
        self.assertEqual(reloaded.history, ())

    def test_concurrent_overlapping_requests_confirm_only_one_booking(self) -> None:
        after_conflict_check = threading.Barrier(2)
        results: dict[str, Job] = {}
        errors: dict[str, BaseException] = {}

        def run_booking(
            slot_key: str,
            job_id: str,
            user_id: str,
            start: datetime,
            end: datetime,
        ) -> None:
            try:
                service = SqliteBookingService(self.db_path, self.clock)
                original_get_bookings = service.repository.get_bookings_for_space

                def synced_get_bookings(space_id: str):
                    bookings = original_get_bookings(space_id)
                    # Оба потока завершают чтение в ConflictCheckTool, видя свободный слот,
                    # и одновременно выходят на границу атомарной записи CONFIRMED.
                    after_conflict_check.wait(timeout=5)
                    return bookings

                service.repository.get_bookings_for_space = synced_get_bookings  # type: ignore[method-assign]
                results[slot_key] = service.create(
                    make_fields(
                        job_id=job_id,
                        user_id=user_id,
                        space_id="CW-10",
                        start_time=start,
                        end_time=end,
                    )
                )
            except BaseException as exc:
                errors[slot_key] = exc
                after_conflict_check.abort()

        t1 = threading.Thread(
            target=run_booking,
            args=("first", "job-race-1", "user-1", dt(14, 0), dt(16, 0)),
            daemon=True,
        )
        t2 = threading.Thread(
            target=run_booking,
            args=("second", "job-race-2", "user-2", dt(15, 0), dt(17, 0)),
            daemon=True,
        )
        t1.start()
        t2.start()

        deadline = time.monotonic() + 10.0
        for thread in (t1, t2):
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

        if t1.is_alive() or t2.is_alive():
            after_conflict_check.abort()
            self.fail("Конкурентный тест бронирования не завершился за 10 секунд")

        self.assertEqual(errors, {})
        first = results["first"]
        second = results["second"]

        statuses = sorted([first.status, second.status])
        self.assertEqual(statuses, ["CANCELLED", "CONFIRMED"])

        cancelled = first if first.status == "CANCELLED" else second
        self.assertEqual(cancelled.history[-1].error_code, "SPACE_UNAVAILABLE")

        # Убеждаемся, что после повторного чтения из БД подтверждена ровно одна бронь
        repo = SqliteJobRepository(self.db_path)
        db_statuses = sorted(
            [
                repo.get("job-race-1").status,  # type: ignore[union-attr]
                repo.get("job-race-2").status,  # type: ignore[union-attr]
            ]
        )
        self.assertEqual(db_statuses, ["CANCELLED", "CONFIRMED"])

    def test_create_idempotent_parallel_retries_run_once_and_replay_after_restart(self) -> None:
        payload = {"space_id": "CW-10", "start_time": dt(14, 0), "end_time": dt(16, 0)}
        payload_hash = compute_payload_hash("create_job", payload)
        first_entered = threading.Event()
        second_started = threading.Event()
        action_calls = 0
        calls_lock = threading.Lock()
        results: dict[str, tuple[IdempotencyRecord, bool]] = {}
        errors: dict[str, BaseException] = {}

        def run_first() -> None:
            nonlocal action_calls
            try:
                service = SqliteBookingService(self.db_path, self.clock)

                def traced_build(job: Job) -> tuple[int, dict[str, object]]:
                    nonlocal action_calls
                    with calls_lock:
                        action_calls += 1
                    first_entered.set()
                    second_started.wait(timeout=5)
                    # Даём второму потоку выйти на ожидание BEGIN IMMEDIATE до коммита
                    time.sleep(0.05)
                    return build_job_http_response(job)

                results["first"] = service.create_idempotent(
                    user_id="user-1",
                    idempotency_key="req-parallel-1",
                    fields=make_fields(job_id="job-par-1"),
                    payload_hash=payload_hash,
                    build_response=traced_build,
                )
            except BaseException as exc:
                errors["first"] = exc
                first_entered.set()

        def run_second() -> None:
            nonlocal action_calls
            try:
                service = SqliteBookingService(self.db_path, self.clock)

                def should_not_run(job: Job) -> tuple[int, dict[str, object]]:
                    nonlocal action_calls
                    with calls_lock:
                        action_calls += 1
                    return build_job_http_response(job)

                second_started.set()
                results["second"] = service.create_idempotent(
                    user_id="user-1",
                    idempotency_key="req-parallel-1",
                    fields=make_fields(job_id="job-par-2"),
                    payload_hash=payload_hash,
                    build_response=should_not_run,
                )
            except BaseException as exc:
                errors["second"] = exc

        t1 = threading.Thread(target=run_first, daemon=True)
        t2 = threading.Thread(target=run_second, daemon=True)
        t1.start()
        self.assertTrue(first_entered.wait(timeout=5), "Первый поток не вошёл в транзакцию")
        t2.start()

        deadline = time.monotonic() + 10.0
        for thread in (t1, t2):
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if t1.is_alive() or t2.is_alive():
            self.fail("Параллельный тест идемпотентности не завершился за 10 секунд")

        self.assertEqual(errors, {})
        self.assertEqual(action_calls, 1)

        rec1, replayed1 = results["first"]
        rec2, replayed2 = results["second"]
        self.assertEqual((replayed1, replayed2), (False, True))
        self.assertEqual(rec1.job_id, "job-par-1")
        self.assertEqual(rec2.job_id, "job-par-1")
        self.assertEqual(rec1.response_status, 201)
        self.assertEqual(rec2.response_body, rec1.response_body)

        # После перезапуска (новый сервис) повтор возвращает тот же ответ и не запускает проверки
        restarted_service = SqliteBookingService(self.db_path, self.clock)
        rec3, replayed3 = restarted_service.create_idempotent(
            user_id="user-1",
            idempotency_key="req-parallel-1",
            fields=make_fields(job_id="job-par-3"),
            payload_hash=payload_hash,
            build_response=build_job_http_response,
        )
        self.assertTrue(replayed3)
        self.assertEqual(rec3.job_id, "job-par-1")
        self.assertEqual(rec3.response_body, rec1.response_body)

        # Вторая заявка job-par-2 не создавалась
        self.assertIsNone(SqliteJobRepository(self.db_path).get("job-par-2"))

    def test_create_idempotent_rolls_back_job_when_idempotency_write_fails(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                """
                CREATE TRIGGER fail_idempotency_insert
                BEFORE INSERT ON idempotency_keys
                BEGIN
                    SELECT RAISE(ABORT, 'simulated idempotency write failure');
                END
                """
            )
            conn.commit()
        finally:
            conn.close()

        payload_hash = compute_payload_hash(
            "create_job", {"space_id": "CW-10", "start_time": dt(14, 0), "end_time": dt(16, 0)}
        )
        service = SqliteBookingService(self.db_path, self.clock)
        with self.assertRaisesRegex(
            sqlite3.IntegrityError, "simulated idempotency write failure"
        ):
            service.create_idempotent(
                user_id="user-1",
                idempotency_key="req-rb-1",
                fields=make_fields(job_id="job-rb-1"),
                payload_hash=payload_hash,
                build_response=build_job_http_response,
            )

        # Откатились и Job, и история, и ключ идемпотентности
        repo = SqliteJobRepository(self.db_path)
        self.assertIsNone(repo.get("job-rb-1"))
        self.assertIsNone(repo.get_idempotency_record("user-1", "req-rb-1"))

        # Снимаем триггер: повтор с тем же ключом подтверждает бронь (не даёт 409 SPACE_UNAVAILABLE)
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("DROP TRIGGER fail_idempotency_insert")
            conn.commit()
        finally:
            conn.close()

        rec, replayed = service.create_idempotent(
            user_id="user-1",
            idempotency_key="req-rb-1",
            fields=make_fields(job_id="job-rb-2"),
            payload_hash=payload_hash,
            build_response=build_job_http_response,
        )
        self.assertFalse(replayed)
        self.assertEqual(rec.response_status, 201)
        self.assertEqual(rec.job_id, "job-rb-2")

    def test_create_idempotent_leaves_key_available_after_transient_schedule_503(self) -> None:
        schedule = FlakyScheduleSource(fail_times=1)
        service = SqliteBookingService(self.db_path, self.clock, schedule=schedule)
        payload = {"space_id": "ROOM-204", "start_time": dt(14, 0), "end_time": dt(16, 0)}
        payload_hash = compute_payload_hash("create_job", payload)
        fields = make_fields(
            job_id="job-503-1",
            user_id="teacher-1",
            role="teacher",
            space_id="ROOM-204",
            space_category="classroom",
        )

        # Первая попытка падает на внешнем расписании (503) -> транзакция откатывается
        with self.assertRaises(ScheduleUnavailableError):
            service.create_idempotent(
                user_id="teacher-1",
                idempotency_key="req-503",
                fields=fields,
                payload_hash=payload_hash,
                build_response=build_job_http_response,
            )

        self.assertIsNone(
            SqliteJobRepository(self.db_path).get_idempotency_record("teacher-1", "req-503")
        )

        # Повтор с тем же Idempotency-Key после восстановления расписания успешно подтверждает бронь
        rec, replayed = service.create_idempotent(
            user_id="teacher-1",
            idempotency_key="req-503",
            fields=make_fields(
                job_id="job-503-2",
                user_id="teacher-1",
                role="teacher",
                space_id="ROOM-204",
                space_category="classroom",
            ),
            payload_hash=payload_hash,
            build_response=build_job_http_response,
        )
        self.assertFalse(replayed)
        self.assertEqual(rec.response_status, 201)
        self.assertEqual(rec.job_id, "job-503-2")
        self.assertEqual(schedule.calls, 2)

    def test_idempotency_keys_persist_across_restart_and_reject_payload_mismatch(self) -> None:
        payload_1 = {
            "space_id": "CW-10",
            "start_time": dt(14, 0),
            "end_time": dt(16, 0),
        }
        # Тот же момент времени в UTC должен давать идентичный отпечаток (ADR-0002)
        payload_1_utc = {
            "space_id": "CW-10",
            "start_time": dt(14, 0).astimezone(timezone.utc),
            "end_time": dt(16, 0).astimezone(timezone.utc),
        }
        payload_other = {
            "space_id": "CW-11",
            "start_time": dt(14, 0),
            "end_time": dt(16, 0),
        }

        hash_1 = compute_payload_hash("create_job", payload_1)
        hash_1_utc = compute_payload_hash("create_job", payload_1_utc)
        hash_other = compute_payload_hash("create_job", payload_other)
        self.assertEqual(hash_1, hash_1_utc)
        self.assertNotEqual(hash_1, hash_other)

        repo = SqliteJobRepository(self.db_path)
        saved = repo.save_idempotency_record(
            IdempotencyRecord(
                user_id="user-1",
                idempotency_key="req-001",
                operation="create_job",
                payload_hash=hash_1,
                job_id="job-105",
                response_status=201,
                response_body={"job_id": "job-105", "status": "CONFIRMED"},
            )
        )
        self.assertIsNotNone(saved.created_at)

        # Имитируем перезапуск: новый экземпляр SqliteJobRepository читает ключ из БД
        restarted = SqliteJobRepository(self.db_path)
        replay = restarted.check_idempotency(
            "user-1",
            "req-001",
            operation="create_job",
            payload_hash=hash_1_utc,
        )
        self.assertIsNotNone(replay)
        assert replay is not None
        self.assertEqual(replay.response_status, 201)
        self.assertEqual(replay.job_id, "job-105")
        self.assertEqual(replay.response_body["status"], "CONFIRMED")

        # Тот же ключ с другим телом -> PayloadMismatch (IDEMPOTENCY_KEY_PAYLOAD_MISMATCH)
        with self.assertRaises(PayloadMismatch) as caught:
            restarted.check_idempotency(
                "user-1",
                "req-001",
                operation="create_job",
                payload_hash=hash_other,
            )
        self.assertEqual(caught.exception.code, "IDEMPOTENCY_KEY_PAYLOAD_MISMATCH")

        # Тот же ключ у другого пользователя независим
        self.assertIsNone(
            restarted.check_idempotency(
                "user-2",
                "req-001",
                operation="create_job",
                payload_hash=hash_other,
            )
        )

    def test_check_in_persists_and_blocks_subsequent_cancel(self) -> None:
        service = SqliteBookingService(self.db_path, self.clock)
        job = service.create(make_fields(job_id="job-checkin-1"))
        self.assertEqual(job.status, "CONFIRMED")

        job.check_in(dt(14, 5), user_id="user-1")
        reloaded = SqliteJobRepository(self.db_path).get("job-checkin-1")
        assert reloaded is not None
        self.assertEqual(reloaded.status, "USED")

        with self.assertRaises(InvalidStateTransition):
            reloaded.cancel(user_id="user-1", role="student")

        # Статус в БД после отклонённого перехода остался USED
        after_reject = SqliteJobRepository(self.db_path).get("job-checkin-1")
        assert after_reject is not None
        self.assertEqual(after_reject.status, "USED")
