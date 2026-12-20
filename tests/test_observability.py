from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
import io
import json
import logging
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from campusspot.http_api import BookingHandler, _detect_operation, create_booking_api
from campusspot.observability import (
    LOGGER_NAME,
    StructuredJsonFormatter,
    configure_logging,
    emit_event,
    resolve_correlation_id,
    sanitize_log_data,
)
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


class _JsonCaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.setFormatter(StructuredJsonFormatter())
        self.raw_lines: list[str] = []
        self.events: list[dict[str, object]] = []

    def emit(self, record: logging.LogRecord) -> None:
        rendered = self.format(record)
        self.raw_lines.append(rendered)
        self.events.append(json.loads(rendered))


@contextmanager
def _capture_json_logs():
    logger = logging.getLogger(LOGGER_NAME)
    previous_level = logger.level
    logger.setLevel(logging.DEBUG)
    handler = _JsonCaptureHandler()
    logger.addHandler(handler)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


@contextmanager
def _running_api_server(
    db_path,
    *,
    schedule_url: str | None,
    clock: FixedClock,
    schedule_timeout_seconds: float = 1.0,
    schedule_total_timeout_seconds: float = 2.0,
):
    apply_migrations_to_path(db_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _QuietBookingHandler)
    server.api = create_booking_api(
        db_path,
        schedule_url=schedule_url,
        clock=clock,
        schedule_timeout_seconds=schedule_timeout_seconds,
        schedule_total_timeout_seconds=schedule_total_timeout_seconds,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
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
) -> tuple[int, dict[str, str], dict[str, object]]:
    req_headers = dict(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
        req_headers["Content-Length"] = str(len(data))
    request = Request(f"{base_url}{path}", data=data, headers=req_headers, method=method)
    try:
        with urlopen(request, timeout=5) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        resp_headers = {k.lower(): v for k, v in err.headers.items()}
        return err.code, resp_headers, json.loads(err.read().decode("utf-8"))


def test_job_events_on_successful_booking_log_start_and_completion(tmp_path) -> None:
    # Arrange
    clock = FixedClock(datetime(2026, 12, 16, 9, 0, tzinfo=TZ_YEKAT))
    db_path = tmp_path / "campusspot.db"

    with _capture_json_logs() as logs, _running_api_server(
        db_path, schedule_url=None, clock=clock
    ) as api_url:
        # Act
        status, resp_headers, body = _http_json(
            api_url,
            "POST",
            "/jobs",
            headers={
                "X-User-Id": "student-1",
                "X-User-Role": "student",
                "Idempotency-Key": "obs-ok-1",
            },
            body={
                "space_id": "CW-10",
                "start_time": "2026-12-16T11:00:00+05:00",
                "end_time": "2026-12-16T12:00:00+05:00",
            },
        )

    # Assert
    assert status == 201
    job_id = str(body["job_id"])
    cid = resp_headers["x-correlation-id"]

    started = [e for e in logs.events if e["event"] == "job_started"]
    finished = [e for e in logs.events if e["event"] == "job_finished"]
    assert len(started) == 1
    assert len(finished) == 1

    start_ev, finish_ev = started[0], finished[0]
    assert start_ev["timestamp"]
    assert start_ev["level"] == "INFO"
    assert start_ev["job_id"] == job_id
    assert start_ev["operation"] == "create_job"
    assert start_ev["correlation_id"] == cid

    assert finish_ev["timestamp"]
    assert finish_ev["level"] == "INFO"
    assert finish_ev["job_id"] == job_id
    assert finish_ev["operation"] == "create_job"
    assert finish_ev["outcome"] == "confirmed"
    assert finish_ev["status"] == "CONFIRMED"
    assert finish_ev["correlation_id"] == cid
    assert "error_code" not in finish_ev
    assert float(finish_ev["duration_ms"]) >= 0.0


def test_job_events_on_expected_refusal_log_error_code_and_same_correlation_id(tmp_path) -> None:
    # Arrange
    clock = FixedClock(datetime(2026, 12, 16, 9, 0, tzinfo=TZ_YEKAT))
    db_path = tmp_path / "campusspot.db"

    with _capture_json_logs() as logs, _running_api_server(
        db_path, schedule_url=None, clock=clock
    ) as api_url:
        # Act: студент пытается забронировать лабораторию (предусмотренный отказ ACCESS_DENIED)
        status, resp_headers, body = _http_json(
            api_url,
            "POST",
            "/jobs",
            headers={
                "X-User-Id": "student-1",
                "X-User-Role": "student",
                "Idempotency-Key": "obs-deny-1",
            },
            body={
                "space_id": "LAB-01",
                "start_time": "2026-12-16T11:00:00+05:00",
                "end_time": "2026-12-16T12:00:00+05:00",
            },
        )

    # Assert
    assert status == 403
    assert body["code"] == "ACCESS_DENIED"
    cid = resp_headers["x-correlation-id"]
    assert body["correlation_id"] == cid

    started = [e for e in logs.events if e["event"] == "job_started"]
    finished = [e for e in logs.events if e["event"] == "job_finished"]
    assert len(started) == 1
    assert len(finished) == 1
    assert started[0]["job_id"] == finished[0]["job_id"]
    assert finished[0]["level"] == "WARNING"
    assert finished[0]["operation"] == "create_job"
    assert finished[0]["outcome"] == "rejected"
    assert finished[0]["error_code"] == "ACCESS_DENIED"
    assert finished[0]["correlation_id"] == cid


def test_correlation_links_creation_background_execution_and_state_reads(tmp_path) -> None:
    # Arrange
    clock = FixedClock(datetime(2026, 12, 16, 9, 0, tzinfo=TZ_YEKAT))
    db_path = tmp_path / "campusspot.db"

    with _capture_json_logs() as logs, FakeScheduleServer() as fake:
        fake.set_schedule("ROOM-301", [])
        with _running_api_server(db_path, schedule_url=fake.base_url, clock=clock) as api_url:
            # Act: 1) создание Job с фоновым HTTP-запросом расписания, 2) чтение статуса, 3) чтение результата
            create_status, create_headers, created = _http_json(
                api_url,
                "POST",
                "/jobs",
                headers={
                    "X-User-Id": "teacher-1",
                    "X-User-Role": "teacher",
                    "Idempotency-Key": "obs-link-1",
                },
                body={
                    "space_id": "ROOM-301",
                    "start_time": "2026-12-16T12:00:00+05:00",
                    "end_time": "2026-12-16T13:00:00+05:00",
                },
            )
            job_id = str(created["job_id"])
            read_headers_in = {"X-User-Id": "teacher-1", "X-User-Role": "teacher"}
            state_status, state_headers, _ = _http_json(
                api_url, "GET", f"/jobs/{job_id}", headers=read_headers_in
            )
            result_status, result_headers, _ = _http_json(
                api_url, "GET", f"/jobs/{job_id}/result", headers=read_headers_in
            )
            replay_status, replay_headers, _ = _http_json(
                api_url,
                "POST",
                "/jobs",
                headers={
                    "X-User-Id": "teacher-1",
                    "X-User-Role": "teacher",
                    "Idempotency-Key": "obs-link-1",
                },
                body={
                    "space_id": "ROOM-301",
                    "start_time": "2026-12-16T12:00:00+05:00",
                    "end_time": "2026-12-16T13:00:00+05:00",
                },
            )

    # Assert: все HTTP-запросы различимы по своему correlation_id
    assert create_status == 201
    assert state_status == 200
    assert result_status == 200
    assert replay_status == 201

    cid_create = create_headers["x-correlation-id"]
    cid_state = state_headers["x-correlation-id"]
    cid_result = result_headers["x-correlation-id"]
    cid_replay = replay_headers["x-correlation-id"]
    assert len({cid_create, cid_state, cid_result, cid_replay}) == 4

    # Все события данной Job связываются общим job_id
    job_events = [e for e in logs.events if e.get("job_id") == job_id]
    assert {e["correlation_id"] for e in job_events} == {
        cid_create,
        cid_state,
        cid_result,
        cid_replay,
    }

    # События фонового выполнения (поток schedule-http) содержат cid_create и job_id
    bg_events = [
        e
        for e in job_events
        if e.get("component") == "schedule_adapter" and e.get("background") is True
    ]
    assert len(bg_events) >= 2
    assert all(e["correlation_id"] == cid_create for e in bg_events)
    assert any(e["event"] == "schedule_attempt_finished" and e["outcome"] == "ok" for e in bg_events)

    # Последующие запросы состояния/результата имеют свои correlation_id и тот же job_id
    state_reads = [
        e for e in job_events if e["event"] == "job_read" and e["operation"] == "read_job"
    ]
    result_reads = [
        e for e in job_events if e["event"] == "job_read" and e["operation"] == "read_job_result"
    ]
    replays = [e for e in job_events if e["event"] == "job_replayed"]
    assert len(state_reads) == 1 and state_reads[0]["correlation_id"] == cid_state
    assert len(result_reads) == 1 and result_reads[0]["correlation_id"] == cid_result
    assert len(replays) == 1 and replays[0]["correlation_id"] == cid_replay


def test_external_schedule_failure_logs_background_retries_and_job_error(tmp_path) -> None:
    # Arrange
    clock = FixedClock(datetime(2026, 12, 16, 9, 0, tzinfo=TZ_YEKAT))
    db_path = tmp_path / "campusspot.db"

    with _capture_json_logs() as logs, FakeScheduleServer() as fake:
        fake.enqueue(FakeResponse.error(503), FakeResponse.error(503))
        with _running_api_server(db_path, schedule_url=fake.base_url, clock=clock) as api_url:
            # Act
            status, resp_headers, body = _http_json(
                api_url,
                "POST",
                "/jobs",
                headers={
                    "X-User-Id": "teacher-1",
                    "X-User-Role": "teacher",
                    "Idempotency-Key": "obs-503-1",
                },
                body={
                    "space_id": "ROOM-301",
                    "start_time": "2026-12-16T12:00:00+05:00",
                    "end_time": "2026-12-16T13:00:00+05:00",
                },
            )

    # Assert
    assert status == 503
    assert body["code"] == "EXTERNAL_SCHEDULE_UNAVAILABLE"
    cid = resp_headers["x-correlation-id"]
    assert body["correlation_id"] == cid

    finished = [e for e in logs.events if e["event"] == "job_finished"]
    assert len(finished) == 1
    job_id = finished[0]["job_id"]
    assert finished[0]["level"] == "ERROR"
    assert finished[0]["outcome"] == "failed"
    assert finished[0]["error_code"] == "EXTERNAL_SCHEDULE_UNAVAILABLE"
    assert finished[0]["correlation_id"] == cid

    attempts = [
        e
        for e in logs.events
        if e["event"] == "schedule_attempt_finished" and e["correlation_id"] == cid
    ]
    assert [a["attempt"] for a in attempts] == [1, 2]
    assert all(a["job_id"] == job_id for a in attempts)


def test_artificial_secrets_and_user_documents_never_leak_into_logs(tmp_path) -> None:
    # Arrange
    clock = FixedClock(datetime(2026, 12, 16, 9, 0, tzinfo=TZ_YEKAT))
    db_path = tmp_path / "campusspot.db"
    artificial_secrets = [
        "SUPER_SECRET_BEARER_TOKEN_98765",
        "SUPER_SECRET_API_KEY_54321",
        "SUPER_SECRET_COOKIE_11111",
        "CONFIDENTIAL_USER_DOCUMENT_BODY_777",
        "UPSTREAM_SECRET_DB_PASSWORD_444",
        "INLINE_SECRET_CREDENTIAL_222",
    ]

    with _capture_json_logs() as logs, FakeScheduleServer() as fake:
        fake.enqueue(
            FakeResponse(
                status=500,
                body={"detail": "postgres://admin:UPSTREAM_SECRET_DB_PASSWORD_444@db:5432/app"},
            )
        )
        with _running_api_server(db_path, schedule_url=fake.base_url, clock=clock) as api_url:
            # Act 1: запрос с секретными заголовками и «пользовательским документом» в теле
            bad_status, _, _ = _http_json(
                api_url,
                "POST",
                "/jobs",
                headers={
                    "X-User-Id": "teacher-1",
                    "X-User-Role": "teacher",
                    "Idempotency-Key": "obs-sec-1",
                    "Authorization": "Bearer SUPER_SECRET_BEARER_TOKEN_98765",
                    "X-Api-Key": "SUPER_SECRET_API_KEY_54321",
                    "Cookie": "session=SUPER_SECRET_COOKIE_11111",
                    "X-Correlation-ID": "Bearer SUPER_SECRET_BEARER_TOKEN_98765",
                },
                body={
                    "space_id": "ROOM-301",
                    "start_time": "2026-12-16T12:00:00+05:00",
                    "end_time": "2026-12-16T13:00:00+05:00",
                    "document_content": "CONFIDENTIAL_USER_DOCUMENT_BODY_777",
                },
            )
            # Act 2: сбой внешней зависимости с секретом в теле её ответа
            err_status, _, _ = _http_json(
                api_url,
                "POST",
                "/jobs",
                headers={
                    "X-User-Id": "teacher-1",
                    "X-User-Role": "teacher",
                    "Idempotency-Key": "obs-sec-2",
                    "Authorization": "Bearer SUPER_SECRET_BEARER_TOKEN_98765",
                },
                body={
                    "space_id": "ROOM-301",
                    "start_time": "2026-12-16T12:00:00+05:00",
                    "end_time": "2026-12-16T13:00:00+05:00",
                },
            )
            # Act 3: прямая проверка редактирования секретных полей и строк в emit_event
            emit_event(
                "diagnostic_check",
                component="test",
                operation="secret_guard",
                authorization="Bearer INLINE_SECRET_CREDENTIAL_222",
                document="CONFIDENTIAL_USER_DOCUMENT_BODY_777",
                note="token=INLINE_SECRET_CREDENTIAL_222",
            )

    # Assert
    assert bad_status == 400
    assert err_status == 503
    combined_logs = "\n".join(logs.raw_lines)
    for secret in artificial_secrets:
        assert secret not in combined_logs

    diag = [e for e in logs.events if e["event"] == "diagnostic_check"][0]
    assert diag["authorization"] == "[REDACTED]"
    assert diag["document"] == "[REDACTED]"
    assert diag["note"] == "token=[REDACTED]"


def test_observability_helpers_validate_correlation_id_and_log_level() -> None:
    # Arrange & Act & Assert
    assert resolve_correlation_id({"X-Correlation-ID": "client-req-42"}) == "client-req-42"
    generated = resolve_correlation_id({"X-Correlation-ID": "invalid with spaces"})
    assert generated.startswith("req-")

    sanitized = sanitize_log_data(
        {"dsn": "postgres://u:p@h/db", "nested": ["Bearer abc.def", 42, True]}
    )
    assert sanitized["dsn"] == "[REDACTED]"
    assert sanitized["nested"] == ["Bearer [REDACTED]", 42, True]

    buf = io.StringIO()
    logger = configure_logging("INFO", stream=buf)
    logger.info("plain check postgres://admin:pass123@localhost/db")
    rendered = json.loads(buf.getvalue().strip())
    assert rendered["event"] == "log"
    assert "pass123" not in rendered["message"]
    assert "[REDACTED]" in rendered["message"]

    with pytest.raises(ValueError):
        configure_logging("VERBOSE")

def test_health_requests_log_operations_without_user_headers(tmp_path) -> None:
    clock = FixedClock(datetime(2026, 12, 16, 9, tzinfo=TZ_YEKAT))
    with _capture_json_logs() as logs, _running_api_server(
        tmp_path / "health.db", schedule_url=None, clock=clock
    ) as url:
        expected = {}
        for path, operation in (("/live", "liveness"), ("/ready", "readiness")):
            status, headers, _ = _http_json(url, "GET", path, headers={})
            assert status == 200
            expected[operation] = headers["x-correlation-id"]

    assert expected["liveness"] != expected["readiness"]
    assert {
        event["operation"]: event["correlation_id"]
        for event in logs.events if event["event"] == "http_request_finished"
    } == expected


def test_detect_operation_recognizes_health_and_business_routes() -> None:
    assert _detect_operation("GET", "/live") == "liveness"
    assert _detect_operation("GET", "/ready") == "readiness"
    assert _detect_operation("POST", "/jobs") == "create_job"
    assert _detect_operation("GET", "/jobs/job-1") == "read_job"
    assert _detect_operation("GET", "/jobs/job-1/result") == "read_job_result"
    assert _detect_operation("POST", "/live") == "unknown"
    assert _detect_operation("GET", "/other") == "unknown"

def test_sanitize_normalizes_hyphenated_keys_and_resolve_handles_iterator() -> None:
    sanitized = sanitize_log_data(
        {
            "api-key": "LEAK_API",
            "private-key": "LEAK_PRIV",
            "X-Api-Key": "LEAK_HEADER",
            "raw-body": "LEAK_BODY",
        }
    )
    assert sanitized == {
        "api-key": "[REDACTED]",
        "private-key": "[REDACTED]",
        "X-Api-Key": "[REDACTED]",
        "raw-body": "[REDACTED]",
    }

    one_shot_headers = iter([("X-Request-ID", "iter-req-99")])
    assert resolve_correlation_id(one_shot_headers) == "iter-req-99"
