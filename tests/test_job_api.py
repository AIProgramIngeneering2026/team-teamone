from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
from threading import Thread
from unittest.mock import Mock

import pytest
import yaml

from campusspot.api.errors import ExternalScheduleUnavailableError
from campusspot.http_api import BookingHandler
from campusspot.job_api import BookingAPI
from campusspot.limit_check import FixedClock
from campusspot.storage.migrations import apply_migrations_to_path, get_applied_migrations

BODY = {"space_id": "CW-10", "start_time": "2030-01-01T09:00:00Z",
        "end_time": "2030-01-01T10:00:00Z"}
HEADERS = {"X-User-Id": "alice", "X-User-Role": "student",
           "Content-Type": "application/json", "Idempotency-Key": "booking-1"}


@contextmanager
def running(db, *, schedule=None):
    clock = FixedClock(datetime(2029, 1, 1, tzinfo=timezone.utc))
    apply_migrations_to_path(db)
    with ThreadingHTTPServer(("127.0.0.1", 0), BookingHandler) as server:
        server.api = BookingAPI(db, clock=clock, schedule=schedule)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            worker.join()


def request(port, method="POST", path="/jobs", body=BODY, headers=HEADERS):
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, json.dumps(body) if method == "POST" else None, headers)
        response = conn.getresponse()
        assert response.headers.get_content_type() == "application/json"
        assert response.getheader("Cache-Control") == "no-store"
        raw = response.read()
        if method == "HEAD":
            assert raw == b""
            return response.status, None
        return response.status, json.loads(raw)
    finally:
        conn.close()


def test_concurrent_creation_and_replay_after_restart(tmp_path):
    db = tmp_path / "api.db"
    with running(db) as first, running(db) as second, ThreadPoolExecutor(2) as pool:
        a, b = pool.map(request, [first, second])
        assert a == b and a[0] == 201
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone() == (1,)
    with running(db) as port:
        job = "/jobs/" + a[1]["job_id"]
        assert request(port, "GET", job) == (200, a[1])
        status, result = request(port, "GET", job + "/result")
        assert status == 200 and result["job_id"] == a[1]["job_id"]
        assert [c["tool"] for c in result["checks"]] == ["access_rights", "limit_check", "conflict_check"]
        assert all(c["passed"] for c in result["checks"])
        assert request(port) == a
        assert request(port, body={**BODY, "end_time": "2030-01-01T15:00:00+05:00"}) == a
        status, error = request(port, body={**BODY, "space_id": "CW-11"})
        assert (status, error["code"]) == (409, "IDEMPOTENCY_KEY_PAYLOAD_MISMATCH")
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT job_id FROM jobs").fetchall() == [(a[1]["job_id"],)]


def test_job_status_and_result_are_private(tmp_path):
    with running(tmp_path / "db") as port:
        status, job = request(port)
        assert status == 201
        visitor = {**HEADERS, "X-User-Id": "bob"}
        for suffix in ("", "/result"):
            status, error = request(port, "GET", f"/jobs/{job['job_id']}{suffix}", headers=visitor)
            assert status == 404
            assert error["code"] == "JOB_NOT_FOUND"
            assert set(error) == {"code", "message", "correlation_id"}


def test_replay_does_not_repeat_schedule_check(tmp_path):
    schedule = Mock()
    schedule.get_slots_for_space.return_value = []
    body = {**BODY, "space_id": "ROOM-301"}
    headers = {**HEADERS, "X-User-Role": "teacher"}

    with running(tmp_path / "db", schedule=schedule) as port:
        created = request(port, body=body, headers=headers)
        assert created[0] == 201
        assert request(port, body=body, headers=headers) == created

    schedule.get_slots_for_space.assert_called_once_with("ROOM-301")


@pytest.mark.parametrize("changes,headers,status,code,field", [
    pytest.param({"role": "admin"}, {}, 400, "VALIDATION_ERROR", "/role", id="role-in-body"),
    pytest.param({"status": "USED"}, {}, 400, "VALIDATION_ERROR", "/status", id="status-in-body"),
    pytest.param({}, {"X-User-Role": ""}, 403, "ACCESS_DENIED", None, id="gateway-role"),
    pytest.param({}, {"Idempotency-Key": " "}, 400, "VALIDATION_ERROR", "Idempotency-Key", id="key"),
    pytest.param({"end_time": "2030-01-01"}, {}, 400, "VALIDATION_ERROR", "/end_time", id="date-only"),
    pytest.param({"end_time": "2030-01-01T08:00:00Z"}, {}, 400, "VALIDATION_ERROR", "/end_time", id="reversed-interval"),
    pytest.param({"space_id": "unknown"}, {}, 404, "SPACE_NOT_FOUND", None, id="unknown-space"),
    pytest.param({"end_time": "2030-01-01T19:00:00Z"}, {}, 422, "BOOKING_LIMIT_EXCEEDED", None, id="booking-limit"),
    pytest.param({"space_id": "ROOM-301"}, {"X-User-Role": "teacher"}, 503, "EXTERNAL_SCHEDULE_UNAVAILABLE", None, id="schedule-unavailable"),
])
def test_error_contract(tmp_path, changes, headers, status, code, field):
    db = tmp_path / "db"
    with running(db) as port:
        actual, error = request(port, body={**BODY, **changes}, headers={**HEADERS, **headers})
        assert (actual, error["code"]) == (status, code)
        details = {"errors"} if field is not None else set()
        assert set(error) == {"code", "message", "correlation_id"} | details
        for key in ("message", "correlation_id"):
            assert isinstance(error[key], str) and error[key].strip()
        if field is not None:
            detail, = error["errors"]
            assert set(detail) == {"in", "field", "message"}
            assert detail["in"] == ("body" if field.startswith("/") else "header")
            assert detail["field"] == field
            assert isinstance(detail["message"], str) and detail["message"].strip()
            with closing(sqlite3.connect(db)) as conn:
                assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone() == (0,)


def test_runtime_migrations_on_empty_database(tmp_path):
    db = tmp_path / "empty.sqlite"
    with closing(sqlite3.connect(db)) as conn:
        assert get_applied_migrations(conn) == []

    with running(db) as port:
        with closing(sqlite3.connect(db)) as conn:
            assert "001_initial_schema.sql" in get_applied_migrations(conn)
            assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone() == (0,)
        assert request(port)[0] == 201

    assert apply_migrations_to_path(db) == []
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone() == (1,)


def test_contract_routes_and_response_fields(tmp_path):
    docs = Path(__file__).resolve().parents[1] / "docs/api"
    profile = yaml.safe_load((docs / "jobs-runtime.yaml").read_text("utf8"))
    design = yaml.safe_load((docs / "openapi.yaml").read_text("utf8"))
    with running(tmp_path / "db") as port:
        job_id = None
        for path, item in profile["paths"].items():
            method = "post" if "post" in item else "get"
            status, body = request(port, method.upper(), path.replace("{id}", job_id or ""))
            assert str(status) in item[method]["responses"] and status < 300
            if path in ("/live", "/ready"):
                assert body == {"status": "alive" if path == "/live" else "ready"}
                continue
            job_id = body["job_id"]
            if path.endswith("/result"):
                schema = item[method]["responses"]["200"]["content"]["application/json"]["schema"]
                assert set(body) == set(schema["required"])
                assert all(set(check) == set(schema["properties"]["checks"]["items"]["required"])
                           for check in body["checks"])
            else:
                schemas = design["components"]["schemas"]
                assert set(body) == set(schemas["Job"]["required"] + schemas["IntervalFields"]["required"])
                assert body["status"] in schemas["JobStatus"]["enum"]


def test_denial_snapshot_and_rollback(tmp_path):
    db = tmp_path / "db"
    denied = {**BODY, "space_id": "LAB-01"}
    with running(db) as port:
        first = request(port, body=denied)
        assert first[0] == 403 and first[1]["code"] == "ACCESS_DENIED"
        assert request(port, body=denied) == first
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("""CREATE TRIGGER fail_snapshot BEFORE INSERT ON idempotency_keys
                            BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
        headers = {**HEADERS, "Idempotency-Key": "retry"}
        status, error = request(port, headers=headers)
        assert status == 500
        assert set(error) == {"code", "message", "correlation_id"}
        assert error["code"] == "INTERNAL_ERROR"
        assert error["message"] == "Не удалось обработать запрос."
        with closing(sqlite3.connect(db)) as conn, conn:
            assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone() == (1,)
            conn.execute("DROP TRIGGER fail_snapshot")
        assert request(port, headers=headers)[0] == 201


def test_runtime_creation_contract_matches_design():
    docs = Path(__file__).resolve().parents[1] / "docs/api"
    profile_text = (docs / "jobs-runtime.yaml").read_text("utf8")
    profile = yaml.safe_load(profile_text.replace("./openapi.yaml#", "#"))
    design = yaml.safe_load((docs / "openapi.yaml").read_text("utf8"))
    assert profile["paths"]["/jobs"]["post"] == design["paths"]["/jobs"]["post"]


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "CUSTOM"])
def test_unsupported_method(tmp_path, method):
    with running(tmp_path / "db") as port:
        status, body = request(port, method, "/jobs/example")
        assert status == 404
        if method != "HEAD":
            assert body["code"] == "NOT_FOUND" and body["correlation_id"]


def test_schedule_timeout_retry_and_role_change(tmp_path):
    class Schedule:
        calls = 0

        def get_slots_for_space(self, space_id):
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError()
            return []

    body = {**BODY, "space_id": "ROOM-301"}
    teacher = {**HEADERS, "X-User-Role": "teacher"}
    with running(tmp_path / "db", schedule=Schedule()) as port:
        status, error = request(port, body=body, headers=teacher)
        assert (status, error["code"]) == (503, "EXTERNAL_SCHEDULE_TIMEOUT")
        assert request(port, body=body, headers=teacher)[0] == 201
        for replay in (body, BODY):
            status, error = request(port, body=replay)
            assert (status, error["code"]) == (403, "ACCESS_DENIED")


def test_retry_with_same_key_after_schedule_unavailable(tmp_path):
    schedule = Mock()
    schedule.get_slots_for_space.side_effect = [ExternalScheduleUnavailableError(), []]
    body = {**BODY, "space_id": "ROOM-301"}
    headers = {**HEADERS, "X-User-Role": "teacher"}
    db = tmp_path / "db"

    with running(db, schedule=schedule) as port:
        status, error = request(port, body=body, headers=headers)
        assert (status, error["code"]) == (503, "EXTERNAL_SCHEDULE_UNAVAILABLE")
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone() == (0,)

        result = request(port, body=body, headers=headers)
        assert result[0] == 201
        assert result[1]["status"] == "CONFIRMED"
        assert request(port, body=body, headers=headers) == result

    assert schedule.get_slots_for_space.call_count == 2


def test_runtime_migrations_reject_conflicting_schema(tmp_path):
    db = tmp_path / "conflict.sqlite"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE jobs (legacy_column TEXT)")

    with pytest.raises(sqlite3.OperationalError, match="table jobs already exists"):
        apply_migrations_to_path(db)

    with closing(sqlite3.connect(db)) as conn:
        assert get_applied_migrations(conn) == []
        assert [row[1] for row in conn.execute("PRAGMA table_info(jobs)")] == ["legacy_column"]


@pytest.mark.parametrize(
    "booking_end, expected_status, expected_job_status, expected_error",
    [
        pytest.param(
            "2030-01-01T10:30:00Z", 409, "CANCELLED", "SPACE_UNAVAILABLE",
            id="overlaps-lesson",
        ),
        pytest.param(
            "2030-01-01T10:00:00Z", 201, "CONFIRMED", None,
            id="ends-at-lesson-start",
        ),
    ],
)
def test_classroom_booking_ending_near_lesson_checks_overlap(
    tmp_path, booking_end, expected_status, expected_job_status, expected_error,
):
    from campusspot.conflict_check import InMemoryScheduleSource, ScheduleSlot

    db = tmp_path / "classroom.sqlite"
    space_id = "ROOM-301"
    schedule = InMemoryScheduleSource([
        ScheduleSlot(
            space_id=space_id,
            start_time=datetime(2030, 1, 1, 10, tzinfo=timezone.utc),
            end_time=datetime(2030, 1, 1, 11, tzinfo=timezone.utc),
        ),
    ])
    body = {**BODY, "space_id": space_id, "end_time": booking_end}
    headers = {**HEADERS, "X-User-Role": "teacher"}

    with running(db, schedule=schedule) as port:
        status, response = request(port, body=body, headers=headers)

    assert status == expected_status
    assert response.get("code") == expected_error
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute("SELECT status FROM jobs WHERE space_id = ?", (space_id,)).fetchall()
    assert rows == [(expected_job_status,)]


def test_health_checks_without_user_headers(tmp_path):
    db = tmp_path / "health.sqlite"
    with running(db) as port:
        assert request(port, "GET", "/ready", headers={}) == (200, {"status": "ready"})
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DROP TABLE job_check_history")
        assert request(port, "GET", "/ready", headers={}) == (503, {"status": "not_ready"})
        assert request(port, "GET", "/live", headers={}) == (200, {"status": "alive"})
        assert request(port, "GET", "/jobs/test", headers={})[0] != 200
