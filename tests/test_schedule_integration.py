from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
import json
import sqlite3
import threading
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

import campusspot.schedule_adapter as schedule_adapter_module
from campusspot.api.errors import (
    ExternalScheduleBadResponseError,
    ExternalScheduleTimeoutError,
    ExternalScheduleUnavailableError,
)
from campusspot.http_api import BookingHandler, create_booking_api
from campusspot.schedule_adapter import HttpScheduleAdapter
from campusspot.storage import apply_migrations_to_path
from tests.fake_schedule import FakeResponse, FakeScheduleServer


TZ_YEKAT = timezone(timedelta(hours=5))


class FixedClock:
    def __init__(self, current: datetime) -> None:
        self._current = current

    def now(self) -> datetime:
        return self._current


class _QuietBookingHandler(BookingHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


@contextmanager
def _running_api_server(
    db_path, *, schedule_url: str | None, clock: FixedClock, **schedule_timeouts: float,
):
    apply_migrations_to_path(db_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _QuietBookingHandler)
    server.api = create_booking_api(db_path, schedule_url=schedule_url, clock=clock, **schedule_timeouts)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", server.api
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _http_json(
    base_url: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str],
    body: dict[str, object] | None = None,
) -> tuple[int, dict[str, object]]:
    req_headers = dict(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
        req_headers["Content-Length"] = str(len(data))
    request = Request(f"{base_url}{path}", data=data, headers=req_headers, method=method)
    try:
        with urlopen(request, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


@pytest.mark.parametrize(
    ("base_url", "timeout", "total_timeout"),
    [
        ("", 1.0, 3.0),
        ("ftp://example.com", 1.0, 3.0),
        ("http://127.0.0.1:8080", 0.0, 3.0),
        ("http://127.0.0.1:8080", -1.0, 3.0),
        ("http://127.0.0.1:8080", 1.0, 0.0),
        ("http://127.0.0.1:8080", 1.0, float("nan")),
    ],
)
def test_http_schedule_adapter_with_invalid_config_raises_value_error(
    base_url: str, timeout: float, total_timeout: float,
) -> None:
    with pytest.raises(ValueError):
        HttpScheduleAdapter(base_url, timeout_seconds=timeout, total_timeout_seconds=total_timeout)


def test_http_schedule_adapter_with_fake_server_parses_slots() -> None:
    # Arrange
    with FakeScheduleServer() as fake:
        fake.set_schedule(
            "ROOM-301",
            [
                {
                    "start_time": "2026-12-14T10:00:00+05:00",
                    "end_time": "2026-12-14T11:30:00+05:00",
                    "title": "Математический анализ",
                }
            ],
        )
        expected_url = fake.base_url
        adapter = HttpScheduleAdapter(f"{expected_url}/")

        # Act
        slots = adapter.get_slots_for_space("ROOM-301")

    # Assert
    assert adapter.base_url == expected_url
    assert len(slots) == 1
    assert slots[0].space_id == "ROOM-301"
    assert slots[0].start_time == datetime(2026, 12, 14, 10, 0, tzinfo=TZ_YEKAT)
    assert slots[0].end_time == datetime(2026, 12, 14, 11, 30, tzinfo=TZ_YEKAT)
    assert slots[0].title == "Математический анализ"
    assert fake.requests[0].headers["accept"] == "application/json"


def test_http_schedule_adapter_reads_body_before_rejecting_wrong_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    class ReadTrackingResponse:
        def __init__(self, response) -> None:
            self._response = response
            self.read_count = 0
            self.body = b""

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return self._response.__exit__(exc_type, exc, traceback)

        def __getattr__(self, name):
            return getattr(self._response, name)

        def read(self) -> bytes:
            self.read_count += 1
            self.body = self._response.read()
            return self.body

    with FakeScheduleServer() as fake:
        fake.enqueue(
            FakeResponse(
                status=201,
                body={"space_id": "ROOM-301", "slots": []},
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "X-Schedule-Contract": "v1",
                },
            )
        )
        adapter = HttpScheduleAdapter(fake.base_url)
        real_urlopen = schedule_adapter_module.urlopen
        tracked_responses: list[ReadTrackingResponse] = []

        def tracking_urlopen(*args, **kwargs):
            tracked = ReadTrackingResponse(real_urlopen(*args, **kwargs))
            tracked_responses.append(tracked)
            return tracked

        monkeypatch.setattr(schedule_adapter_module, "urlopen", tracking_urlopen)

        # Act & Assert
        with pytest.raises(ExternalScheduleBadResponseError):
            adapter.get_slots_for_space("ROOM-301")

    # The response had a readable body, but status 201 violates the GET contract (200 only).
    assert tracked_responses[0].read_count == 1
    assert json.loads(tracked_responses[0].body.decode("utf-8")) == {
        "space_id": "ROOM-301",
        "slots": [],
    }
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Type": "application/json; charset=utf-8"},
        {"Content-Type": "text/plain", "X-Schedule-Contract": "v1"},
        {"Content-Type": "application/json", "X-Schedule-Contract": "v2"},
    ],
    ids=["missing-contract-header", "wrong-content-type", "unsupported-contract-version"],
)
def test_http_schedule_adapter_rejects_missing_or_invalid_contract_headers(
    headers: dict[str, str],
) -> None:
    with FakeScheduleServer() as fake:
        fake.enqueue(
            FakeResponse(
                status=200,
                body={"space_id": "ROOM-301", "slots": []},
                headers=headers,
            )
        )
        adapter = HttpScheduleAdapter(fake.base_url)

        with pytest.raises(ExternalScheduleBadResponseError):
            adapter.get_slots_for_space("ROOM-301")

        assert len(fake.requests) == 1


def test_http_schedule_adapter_with_transport_failures_raises_domain_errors() -> None:
    # Arrange & Act & Assert
    with FakeScheduleServer() as fake:
        adapter = HttpScheduleAdapter(fake.base_url, timeout_seconds=0.05)

        fake.enqueue(FakeResponse.json_ok("ROOM-301", [], delay_seconds=0.25))
        with pytest.raises(ExternalScheduleTimeoutError):
            adapter.get_slots_for_space("ROOM-301")

        fake.enqueue(FakeResponse.error(503), FakeResponse.error(503))
        with pytest.raises(ExternalScheduleUnavailableError):
            adapter.get_slots_for_space("ROOM-301")

        fake.enqueue(FakeResponse(drop_connection=True))
        with pytest.raises(ExternalScheduleUnavailableError):
            adapter.get_slots_for_space("ROOM-301")

        fake.enqueue(FakeResponse(status=200, body="not-json"))
        with pytest.raises(ExternalScheduleBadResponseError):
            adapter.get_slots_for_space("ROOM-301")

        fake.enqueue(
            FakeResponse.json_ok(
                "ROOM-301",
                [{"start_time": "2026-12-14T10:00:00", "end_time": "2026-12-14T11:00:00"}],
            )
        )
        with pytest.raises(ExternalScheduleBadResponseError):
            adapter.get_slots_for_space("ROOM-301")


@pytest.mark.parametrize(
    "slots",
    [
        pytest.param([], id="no-classes"),
        pytest.param(
            [{
                "start_time": "2026-12-14T10:00:00+05:00",
                "end_time": "2026-12-14T11:30:00+05:00",
                "title": "Лекция",
            }],
            id="class-outside-booking",
        ),
    ],
)
def test_post_jobs_classroom_with_free_fake_schedule_confirms_booking(tmp_path, slots) -> None:
    # Arrange
    clock = FixedClock(datetime(2026, 12, 14, 9, 0, tzinfo=TZ_YEKAT))
    db_path = tmp_path / "campusspot.db"
    headers = {
        "X-User-Id": "teacher-1",
        "X-User-Role": "teacher",
        "Idempotency-Key": "schedule-ok-1",
    }

    with FakeScheduleServer() as fake:
        fake.set_schedule("ROOM-301", slots)
        with _running_api_server(db_path, schedule_url=fake.base_url, clock=clock) as (
            api_url,
            _,
        ):
            # Act
            create_status, created = _http_json(
                api_url,
                "POST",
                "/jobs",
                headers=headers,
                body={
                    "space_id": "ROOM-301",
                    "start_time": "2026-12-14T12:00:00+05:00",
                    "end_time": "2026-12-14T13:30:00+05:00",
                },
            )
            job_id = str(created["job_id"])
            read_headers = {"X-User-Id": "teacher-1", "X-User-Role": "teacher"}
            get_status, fetched = _http_json(
                api_url, "GET", f"/jobs/{job_id}", headers=read_headers
            )
            result_status, result_body = _http_json(
                api_url, "GET", f"/jobs/{job_id}/result", headers=read_headers
            )

    # Assert
    assert create_status == 201
    assert created["status"] == "CONFIRMED"
    assert created["space_id"] == "ROOM-301"
    assert get_status == 200
    assert fetched["status"] == "CONFIRMED"
    assert result_status == 200
    assert result_body["status"] == "CONFIRMED"
    assert {"tool": "conflict_check", "passed": True, "code": None} in result_body["checks"]
    assert len(fake.requests) == 1
    assert fake.requests[0].path == "/v1/spaces/ROOM-301/schedule"


def test_post_jobs_rejects_schedule_for_a_different_classroom(tmp_path) -> None:
    db_path = tmp_path / "campusspot.db"
    clock = FixedClock(datetime(2026, 12, 14, 9, 0, tzinfo=TZ_YEKAT))
    headers = {
        "X-User-Id": "teacher-1",
        "X-User-Role": "teacher",
        "Idempotency-Key": "schedule-wrong-room-1",
    }
    booking = {
        "space_id": "ROOM-301",
        "start_time": "2026-12-14T12:00:00+05:00",
        "end_time": "2026-12-14T13:30:00+05:00",
    }

    with FakeScheduleServer() as fake:
        fake.enqueue(FakeResponse.json_ok("ROOM-302", []))
        with _running_api_server(db_path, schedule_url=fake.base_url, clock=clock) as (api_url, _):
            status, body = _http_json(api_url, "POST", "/jobs", headers=headers, body=booking)

    assert (status, body.get("code")) == (503, "EXTERNAL_SCHEDULE_BAD_RESPONSE")
    assert "job_id" not in body
    assert [request.path for request in fake.requests] == ["/v1/spaces/ROOM-301/schedule"]
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone() == (0,)


def test_post_jobs_rejects_schedule_with_slots_object(tmp_path) -> None:
    db_path = tmp_path / "campusspot.db"
    clock = FixedClock(datetime(2026, 12, 14, 9, 0, tzinfo=TZ_YEKAT))
    headers = {
        "X-User-Id": "teacher-1",
        "X-User-Role": "teacher",
        "Idempotency-Key": "schedule-slots-object-1",
    }
    booking = {
        "space_id": "ROOM-301",
        "start_time": "2026-12-14T12:00:00+05:00",
        "end_time": "2026-12-14T13:30:00+05:00",
    }

    with FakeScheduleServer() as fake:
        fake.enqueue(FakeResponse(body={"space_id": "ROOM-301", "slots": {}}))
        with _running_api_server(db_path, schedule_url=fake.base_url, clock=clock) as (api_url, _):
            status, body = _http_json(api_url, "POST", "/jobs", headers=headers, body=booking)

    assert (status, body.get("code")) == (503, "EXTERNAL_SCHEDULE_BAD_RESPONSE")
    assert "job_id" not in body
    assert [request.path for request in fake.requests] == ["/v1/spaces/ROOM-301/schedule"]
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone() == (0,)


@pytest.mark.parametrize(
    ("attempt_timeout", "total_timeout", "header_delay", "body_delay"),
    [
        pytest.param(0.4, 3.0, 2.5, 0.0, id="attempt-times-out-waiting-for-headers"),
        pytest.param(2.0, 0.55, 0.35, 0.35, id="headers-and-body-exceed-total-budget"),
    ],
)
def test_post_jobs_with_slow_schedule_returns_timeout_without_saving_booking(
    tmp_path, attempt_timeout, total_timeout, header_delay, body_delay,
) -> None:
    db_path = tmp_path / "campusspot.db"
    clock = FixedClock(datetime(2026, 12, 14, 9, 0, tzinfo=TZ_YEKAT))
    headers = {
        "X-User-Id": "teacher-1",
        "X-User-Role": "teacher",
        "Idempotency-Key": "schedule-too-slow-1",
    }
    booking = {
        "space_id": "ROOM-301",
        "start_time": "2026-12-14T12:00:00+05:00",
        "end_time": "2026-12-14T13:30:00+05:00",
    }

    with FakeScheduleServer() as fake:
        fake.set_default_response(FakeResponse(
            body={"space_id": "ROOM-301", "slots": []},
            delay_seconds=header_delay,
            body_delay_seconds=body_delay,
        ))
        with _running_api_server(
            db_path,
            schedule_url=fake.base_url,
            clock=clock,
            schedule_timeout_seconds=attempt_timeout,
            schedule_total_timeout_seconds=total_timeout,
        ) as (api_url, _):
            started = monotonic()
            status, body = _http_json(api_url, "POST", "/jobs", headers=headers, body=booking)
            elapsed = monotonic() - started

    assert (status, body.get("code")) == (503, "EXTERNAL_SCHEDULE_TIMEOUT")
    assert "job_id" not in body
    assert elapsed < 1.5
    assert fake.requests[0].path == "/v1/spaces/ROOM-301/schedule"
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone() == (0,)


def test_post_jobs_classroom_with_overlapping_fake_class_returns_conflict(tmp_path) -> None:
    # Arrange
    clock = FixedClock(datetime(2026, 12, 14, 9, 0, tzinfo=TZ_YEKAT))
    db_path = tmp_path / "campusspot.db"
    headers = {
        "X-User-Id": "teacher-1",
        "X-User-Role": "teacher",
        "Idempotency-Key": "schedule-conflict-1",
    }

    with FakeScheduleServer() as fake:
        fake.set_schedule(
            "ROOM-301",
            [
                {
                    "start_time": "2026-12-14T10:00:00+05:00",
                    "end_time": "2026-12-14T11:30:00+05:00",
                    "title": "Физика",
                }
            ],
        )
        with _running_api_server(db_path, schedule_url=fake.base_url, clock=clock) as (
            api_url,
            api,
        ):
            # Act
            status, body = _http_json(
                api_url,
                "POST",
                "/jobs",
                headers=headers,
                body={
                    "space_id": "ROOM-301",
                    "start_time": "2026-12-14T10:30:00+05:00",
                    "end_time": "2026-12-14T12:00:00+05:00",
                },
            )
            record = api.store.get_idempotency_record("teacher-1", "schedule-conflict-1")
            assert record is not None and record.job_id is not None
            result_status, result_body = _http_json(
                api_url,
                "GET",
                f"/jobs/{record.job_id}/result",
                headers={"X-User-Id": "teacher-1", "X-User-Role": "teacher"},
            )

    # Assert
    assert status == 409
    assert body["code"] == "SPACE_UNAVAILABLE"
    assert result_status == 200
    assert result_body["status"] == "CANCELLED"
    assert result_body["checks"][-1] == {
        "tool": "conflict_check",
        "passed": False,
        "code": "SPACE_UNAVAILABLE",
    }
    assert len(fake.requests) == 1


def test_post_jobs_classroom_without_schedule_url_returns_503(tmp_path) -> None:
    # Arrange
    clock = FixedClock(datetime(2026, 12, 14, 9, 0, tzinfo=TZ_YEKAT))
    db_path = tmp_path / "campusspot.db"
    headers = {
        "X-User-Id": "teacher-1",
        "X-User-Role": "teacher",
        "Idempotency-Key": "schedule-missing-1",
    }

    with _running_api_server(db_path, schedule_url=None, clock=clock) as (api_url, _):
        # Act
        status, body = _http_json(
            api_url,
            "POST",
            "/jobs",
            headers=headers,
            body={
                "space_id": "ROOM-301",
                "start_time": "2026-12-14T12:00:00+05:00",
                "end_time": "2026-12-14T13:30:00+05:00",
            },
        )

    # Assert
    assert status == 503
    assert body["code"] == "EXTERNAL_SCHEDULE_UNAVAILABLE"


def test_http_schedule_adapter_with_mismatched_space_id_raises_unavailable() -> None:
    # Arrange
    with FakeScheduleServer() as fake:
        adapter = HttpScheduleAdapter(fake.base_url)
        fake.enqueue(
            FakeResponse.json_ok(
                "ROOM-999",
                [
                    {
                        "start_time": "2026-12-14T10:00:00+05:00",
                        "end_time": "2026-12-14T11:30:00+05:00",
                        "title": "Чужая пара",
                    }
                ],
            )
        )

        # Act & Assert
        with pytest.raises(ExternalScheduleBadResponseError):
            adapter.get_slots_for_space("ROOM-301")


@pytest.mark.parametrize(
    ("responses", "expected", "calls"),
    [
        pytest.param((503, 200), (201, "CONFIRMED"), 2, id="temporary-failure"),
        pytest.param((403, 200), (503, "EXTERNAL_SCHEDULE_BAD_RESPONSE"), 1, id="refused"),
        pytest.param((502, 504), (503, "EXTERNAL_SCHEDULE_UNAVAILABLE"), 2, id="limit"),
    ],
)
def test_post_jobs_schedule_retries(tmp_path, responses, expected, calls) -> None:
    db_path = tmp_path / "campusspot.db"
    clock = FixedClock(datetime(2026, 12, 14, 9, 0, tzinfo=TZ_YEKAT))
    headers = {
        "X-User-Id": "teacher-1",
        "X-User-Role": "teacher",
        "Idempotency-Key": "schedule-retry",
    }
    booking = {
        "space_id": "ROOM-301",
        "start_time": "2026-12-14T12:00:00+05:00",
        "end_time": "2026-12-14T13:30:00+05:00",
    }
    with FakeScheduleServer() as fake:
        # После отказа 403 успешный ответ должен остаться в очереди.
        for code in responses:
            fake.enqueue(FakeResponse.json_ok("ROOM-301", []) if code == 200 else FakeResponse.error(code))

        with _running_api_server(db_path, schedule_url=fake.base_url, clock=clock) as (url, _):
            status, body = _http_json(url, "POST", "/jobs", headers=headers, body=booking)

    assert (status, body.get("status") if status == 201 else body.get("code")) == expected
    assert [(r.method, r.path) for r in fake.requests] == [
        ("GET", "/v1/spaces/ROOM-301/schedule")
    ] * calls
    # Повтор GET не создаёт вторую бронь. При ошибке откатывается и ключ.
    count = 1 if status == 201 else 0
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone() == (count,)
        assert conn.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone() == (count,)


def test_schedule_rejects_invalid_slots_after_temporary_failure() -> None:
    with FakeScheduleServer() as fake:
        fake.enqueue(
            FakeResponse.error(503),
            FakeResponse(body={"space_id": "ROOM-301", "slots": {}}),
            FakeResponse.json_ok("ROOM-301", []),
        )
        with pytest.raises(ExternalScheduleBadResponseError):
            HttpScheduleAdapter(fake.base_url).get_slots_for_space("ROOM-301")
        assert len(fake.requests) == 2


def test_schedule_does_not_retry_immediately_with_retry_after() -> None:
    with FakeScheduleServer() as fake:
        fake.enqueue(FakeResponse.error(503, headers={"Retry-After": "30"}))
        with pytest.raises(ExternalScheduleUnavailableError):
            HttpScheduleAdapter(fake.base_url).get_slots_for_space("ROOM-301")
        assert len(fake.requests) == 1


@pytest.mark.parametrize("elapsed", [1.5, 2.0])
def test_schedule_retry_uses_remaining_budget(monkeypatch, elapsed) -> None:
    # Управляем временем без sleep и зависимости от нагрузки на CI.
    now = 0.0
    timeouts = []
    real_urlopen = schedule_adapter_module.urlopen

    def timed_urlopen(request, *, timeout):
        nonlocal now
        timeouts.append(timeout)
        try:
            return real_urlopen(request, timeout=timeout)
        finally:
            if len(timeouts) == 1:
                now += elapsed

    monkeypatch.setattr(schedule_adapter_module, "monotonic", lambda: now)
    monkeypatch.setattr(schedule_adapter_module, "urlopen", timed_urlopen)
    with FakeScheduleServer() as fake:
        fake.enqueue(FakeResponse.error(504), FakeResponse.json_ok("ROOM-301", []))
        adapter = HttpScheduleAdapter(fake.base_url, timeout_seconds=2, total_timeout_seconds=2)

        if elapsed == 2:
            with pytest.raises(ExternalScheduleTimeoutError):
                adapter.get_slots_for_space("ROOM-301")
            assert timeouts == [2]
        else:
            assert adapter.get_slots_for_space("ROOM-301") == []
            assert timeouts == [2, 0.5]
        assert len(fake.requests) == len(timeouts)
