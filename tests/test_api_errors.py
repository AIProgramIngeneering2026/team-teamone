from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import sqlite3
import unittest

from campusspot.access_rights import AccessRightsTool
from campusspot.api import (
    JSON_BODY_MAX_BYTES,
    ExternalScheduleBadResponseError,
    ExternalScheduleTimeoutError,
    ExternalScheduleUnavailableError,
    FieldError,
    GatewayContextError,
    HttpErrorResponse,
    JobNotFoundError,
    MethodNotAllowedError,
    PayloadTooLargeError,
    RequestValidationProblem,
    RouteNotFoundError,
    SpaceNotFoundError,
    UnsupportedMediaTypeError,
    extract_gateway_context,
    invalid_field,
    map_exception_to_error,
    map_tool_result_to_error,
    reject_forbidden_body_fields,
    validate_idempotency_key,
    validate_json_request_meta,
    write_http_error,
)
from campusspot.booking import BOOKING_CHECKS, BookingService
from campusspot.conflict_check import BookingSlot, ConflictCheckTool, InMemoryBookingSource
from campusspot.dispatcher import DispatchInProgress, PayloadMismatch, SlotConflict, creation_params
from campusspot.job import AccessDenied, CheckInWindowClosed, InvalidStateTransition, Job
from campusspot.limit_check import FixedClock, LimitCheckTool
from campusspot.registry import Registry
from campusspot.tool_contract import ToolParams, ToolResult


TZ_YEKAT = timezone(timedelta(hours=5))


def dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 29, hour, minute, tzinfo=TZ_YEKAT)


class _ActiveCountStub:
    def __init__(self, count: int) -> None:
        self._count = count

    def count_active_by_user(self, user_id: str, *, exclude_job_id: str) -> int:
        return self._count


class UnifiedErrorFormatTests(unittest.TestCase):
    def _assert_openapi_error_contract(self, response: HttpErrorResponse) -> dict:
        self.assertGreaterEqual(response.status_code, 400)
        self.assertLessEqual(response.status_code, 599)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

        body = json.loads(response.to_json())
        self.assertTrue(set(body.keys()).issubset({"code", "message", "correlation_id", "errors"}))
        self.assertIn("code", body)
        self.assertIn("message", body)
        self.assertIn("correlation_id", body)
        self.assertTrue(body["message"].strip())
        self.assertTrue(1 <= len(body["correlation_id"]) <= 128)

        if body["code"] in {"VALIDATION_ERROR", "INVALID_NEW_TIME"}:
            self.assertIn("errors", body)
            self.assertGreaterEqual(len(body["errors"]), 1)
            for item in body["errors"]:
                self.assertEqual(set(item.keys()), {"in", "field", "message"})
                self.assertIn(item["in"], {"body", "query", "path", "header"})
        else:
            self.assertNotIn("errors", body)
        return body

    def test_domain_exceptions_map_to_expected_statuses_and_codes(self) -> None:
        # 1. UnknownOperation из Registry -> 400 UNKNOWN_OPERATION
        with self.assertRaises(Exception) as unknown_ctx:
            Registry({}).resolve("nonexistent_tool")
        resp = map_exception_to_error(unknown_ctx.exception, correlation_id="req-1")
        body = self._assert_openapi_error_contract(resp)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(body["code"], "UNKNOWN_OPERATION")
        self.assertEqual(body["correlation_id"], "req-1")

        # 2. ValidationError из creation_params (end_time <= start_time) -> 400 VALIDATION_ERROR + JSON Pointer
        with self.assertRaises(Exception) as val_ctx:
            creation_params(
                {
                    "job_id": "job-1",
                    "user_id": "u-1",
                    "role": "student",
                    "space_id": "CW-10",
                    "space_category": "coworking",
                    "start_time": dt(14, 0),
                    "end_time": dt(14, 0),
                }
            )
        resp = map_exception_to_error(val_ctx.exception, correlation_id="req-2")
        body = self._assert_openapi_error_contract(resp)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(body["code"], "VALIDATION_ERROR")
        self.assertEqual(body["errors"][0]["in"], "body")
        self.assertEqual(body["errors"][0]["field"], "/end_time")

        # 3. Недопустимый переход Job -> 409 INVALID_STATE_TRANSITION
        job = Job(
            ToolParams(
                job_id="job-2",
                user_id="u-1",
                role="student",
                space_id="CW-10",
                space_category="coworking",
                start_time=dt(14, 0),
                end_time=dt(15, 0),
            ),
            required_checks=BOOKING_CHECKS,
        )
        with self.assertRaises(InvalidStateTransition) as trans_ctx:
            job.transition("USED", now=dt(14, 5))
        resp = map_exception_to_error(trans_ctx.exception, correlation_id="req-3")
        body = self._assert_openapi_error_contract(resp)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(body["code"], "INVALID_STATE_TRANSITION")

        # 4. Закрытое окно явки, AccessDenied, PayloadMismatch, DispatchInProgress, SlotConflict, 404/405
        cases = [
            (CheckInWindowClosed("outside"), 409, "CHECK_IN_WINDOW_CLOSED"),
            (AccessDenied("forbidden"), 403, "ACCESS_DENIED"),
            (PayloadMismatch("key-1"), 409, "IDEMPOTENCY_KEY_PAYLOAD_MISMATCH"),
            (DispatchInProgress("job-1"), 409, "IDEMPOTENCY_REQUEST_IN_PROGRESS"),
            (
                SlotConflict(ToolResult(False, "conflict_check", "SPACE_UNAVAILABLE", "busy")),
                409,
                "SPACE_UNAVAILABLE",
            ),
            (JobNotFoundError(), 404, "JOB_NOT_FOUND"),
            (SpaceNotFoundError(), 404, "SPACE_NOT_FOUND"),
            (RouteNotFoundError(), 404, "NOT_FOUND"),
            (MethodNotAllowedError(), 405, "METHOD_NOT_ALLOWED"),
        ]
        for exc, expected_status, expected_code in cases:
            with self.subTest(code=expected_code):
                mapped = map_exception_to_error(exc)
                data = self._assert_openapi_error_contract(mapped)
                self.assertEqual(mapped.status_code, expected_status)
                self.assertEqual(data["code"], expected_code)

    def test_real_tool_refusals_map_to_openapi_errors(self) -> None:
        # AccessRightsTool: student -> lab -> 403 ACCESS_DENIED
        lab_params = ToolParams(
            job_id="job-1",
            user_id="student-1",
            role="student",
            space_id="LAB-01",
            space_category="lab",
            start_time=dt(14, 0),
            end_time=dt(15, 0),
        )
        denied = AccessRightsTool().execute(lab_params)
        resp_denied = map_tool_result_to_error(denied)
        body_denied = self._assert_openapi_error_contract(resp_denied)
        self.assertEqual(resp_denied.status_code, 403)
        self.assertEqual(body_denied["code"], "ACCESS_DENIED")

        # LimitCheckTool: начало в прошлом -> 422 INVALID_NEW_TIME с обязательным errors[]
        past_params = ToolParams(
            job_id="job-2",
            user_id="student-1",
            role="student",
            space_id="CW-10",
            space_category="coworking",
            start_time=dt(10, 0),
            end_time=dt(11, 0),
        )
        invalid_time = LimitCheckTool(FixedClock(dt(12, 0)), _ActiveCountStub(0)).execute(past_params)
        resp_time = map_tool_result_to_error(invalid_time)
        body_time = self._assert_openapi_error_contract(resp_time)
        self.assertEqual(resp_time.status_code, 422)
        self.assertEqual(body_time["code"], "INVALID_NEW_TIME")
        self.assertEqual(body_time["errors"][0]["field"], "/start_time")

        # LimitCheckTool: 2 активные брони -> 422 BOOKING_LIMIT_EXCEEDED
        future_params = ToolParams(
            job_id="job-3",
            user_id="student-1",
            role="student",
            space_id="CW-10",
            space_category="coworking",
            start_time=dt(14, 0),
            end_time=dt(15, 0),
        )
        limit_exceeded = LimitCheckTool(FixedClock(dt(12, 0)), _ActiveCountStub(2)).execute(future_params)
        resp_limit = map_tool_result_to_error(limit_exceeded)
        body_limit = self._assert_openapi_error_contract(resp_limit)
        self.assertEqual(resp_limit.status_code, 422)
        self.assertEqual(body_limit["code"], "BOOKING_LIMIT_EXCEEDED")

        # ConflictCheckTool: занятый слот -> 409 SPACE_UNAVAILABLE
        bookings = InMemoryBookingSource(
            [
                BookingSlot(
                    job_id="job-other",
                    space_id="CW-10",
                    start_time=dt(14, 0),
                    end_time=dt(15, 0),
                    status="CONFIRMED",
                )
            ]
        )
        conflict = ConflictCheckTool(booking_source=bookings).execute(future_params)
        resp_conflict = map_tool_result_to_error(conflict)
        body_conflict = self._assert_openapi_error_contract(resp_conflict)
        self.assertEqual(resp_conflict.status_code, 409)
        self.assertEqual(body_conflict["code"], "SPACE_UNAVAILABLE")

    def test_external_schedule_dependency_errors_return_503(self) -> None:
        for exc, expected_code in (
            (ExternalScheduleTimeoutError(), "EXTERNAL_SCHEDULE_TIMEOUT"),
            (ExternalScheduleBadResponseError(), "EXTERNAL_SCHEDULE_BAD_RESPONSE"),
            (ExternalScheduleUnavailableError(), "EXTERNAL_SCHEDULE_UNAVAILABLE"),
        ):
            with self.subTest(code=expected_code):
                resp = map_exception_to_error(exc)
                body = self._assert_openapi_error_contract(resp)
                self.assertEqual(resp.status_code, 503)
                self.assertEqual(body["code"], expected_code)

    def test_unexpected_internal_errors_never_leak_sql_paths_or_tracebacks(self) -> None:
        raw_errors = [
            sqlite3.OperationalError("no such table: jobs; SELECT * FROM jobs WHERE user_id='secret'"),
            RuntimeError("Traceback (most recent call last): File '/srv/campusspot/db.py', line 42"),
        ]
        for err in raw_errors:
            with self.subTest(err=type(err).__name__):
                resp = map_exception_to_error(err, correlation_id="req-500")
                raw_json = resp.to_json()
                body = self._assert_openapi_error_contract(resp)
                self.assertEqual(resp.status_code, 500)
                self.assertEqual(body["code"], "INTERNAL_ERROR")
                self.assertNotIn("SELECT", raw_json)
                self.assertNotIn("jobs", raw_json)
                self.assertNotIn("Traceback", raw_json)
                self.assertNotIn("/srv/", raw_json)
                self.assertNotIn("secret", raw_json)

    def test_spoofing_user_id_or_role_in_body_is_rejected_and_cannot_act_for_other_user(self) -> None:
        """Критерий приёмки INF-04 (#14): подмена user_id или роли в данных запроса отклоняется."""
        gateway_ctx = extract_gateway_context(
            [("x-user-id", "student-1"), ("x-user-role", "student")]
        )
        self.assertEqual(gateway_ctx.user_id, "student-1")
        self.assertEqual(gateway_ctx.role, "student")

        # 1. Попытка подменить user_id, role или status в JSON-теле -> 400 VALIDATION_ERROR
        spoofed_body = {
            "space_id": "LAB-01",
            "start_time": dt(14, 0).isoformat(),
            "end_time": dt(15, 0).isoformat(),
            "user_id": "admin-99",
            "role": "admin",
            "status": "CONFIRMED",
        }
        with self.assertRaises(RequestValidationProblem) as ctx:
            reject_forbidden_body_fields(spoofed_body)
        resp = map_exception_to_error(ctx.exception)
        body = self._assert_openapi_error_contract(resp)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(body["code"], "VALIDATION_ERROR")
        self.assertEqual(
            {item["field"] for item in body["errors"]},
            {"/user_id", "/role", "/status"},
        )

        # 2. Даже при использовании данных шлюза student не может забронировать lab от имени admin
        service = BookingService(FixedClock(dt(12, 0)))
        job = service.create(
            {
                "job_id": "job-spoof-check",
                "user_id": gateway_ctx.user_id,
                "role": gateway_ctx.role,
                "space_id": "LAB-01",
                "space_category": "lab",
                "start_time": dt(14, 0),
                "end_time": dt(15, 0),
            }
        )
        self.assertEqual(job.status, "CANCELLED")
        self.assertEqual(job.params.user_id, "student-1")
        self.assertEqual(job.params.role, "student")
        self.assertEqual(job.history[-1].error_code, "ACCESS_DENIED")

    def test_gateway_context_rejects_missing_duplicate_or_invalid_headers(self) -> None:
        bad_header_sets = [
            [],
            [("X-User-Id", "u-1")],
            [("X-User-Role", "student")],
            [("X-User-Id", "u-1"), ("x-user-id", "u-2"), ("X-User-Role", "student")],
            [("X-User-Id", "u-1"), ("X-User-Role", "student"), ("X-User-Role", "admin")],
            [("X-User-Id", "   "), ("X-User-Role", "student")],
            [("X-User-Id", "u" * 129), ("X-User-Role", "student")],
            [("X-User-Id", "u-1"), ("X-User-Role", "superuser")],
        ]
        for headers in bad_header_sets:
            with self.subTest(headers=headers):
                with self.assertRaises(GatewayContextError) as ctx:
                    extract_gateway_context(headers)
                resp = map_exception_to_error(ctx.exception)
                body = self._assert_openapi_error_contract(resp)
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(body["code"], "ACCESS_DENIED")

    def test_request_meta_and_idempotency_key_validation(self) -> None:
        # Превышение лимита 16 КиБ -> 413 PAYLOAD_TOO_LARGE
        with self.assertRaises(PayloadTooLargeError) as size_ctx:
            validate_json_request_meta("application/json", b"x" * (JSON_BODY_MAX_BYTES + 1))
        resp_size = map_exception_to_error(size_ctx.exception)
        self.assertEqual(resp_size.status_code, 413)
        self.assertEqual(self._assert_openapi_error_contract(resp_size)["code"], "PAYLOAD_TOO_LARGE")

        # Неверный Content-Type -> 415 UNSUPPORTED_MEDIA_TYPE
        with self.assertRaises(UnsupportedMediaTypeError) as ct_ctx:
            validate_json_request_meta("text/plain", b"{}")
        resp_ct = map_exception_to_error(ct_ctx.exception)
        self.assertEqual(resp_ct.status_code, 415)
        self.assertEqual(self._assert_openapi_error_contract(resp_ct)["code"], "UNSUPPORTED_MEDIA_TYPE")

        # Отсутствующий или некорректный Idempotency-Key -> 400 VALIDATION_ERROR (in: header)
        for bad_headers in ([], [("Idempotency-Key", "bad key with spaces")], [("Idempotency-Key", "a" * 65)]):
            with self.subTest(headers=bad_headers):
                with self.assertRaises(RequestValidationProblem) as key_ctx:
                    validate_idempotency_key(bad_headers)
                resp_key = map_exception_to_error(key_ctx.exception)
                body_key = self._assert_openapi_error_contract(resp_key)
                self.assertEqual(resp_key.status_code, 400)
                self.assertEqual(body_key["errors"][0]["in"], "header")
                self.assertEqual(body_key["errors"][0]["field"], "Idempotency-Key")

        self.assertEqual(validate_idempotency_key({"idempotency-key": "req-001"}), "req-001")

    def test_error_response_forbids_200_and_requires_errors_for_validation(self) -> None:
        with self.assertRaises(ValueError):
            HttpErrorResponse(200, "INTERNAL_ERROR", "Ошибка", "req-1")
        with self.assertRaises(ValueError):
            HttpErrorResponse(400, "VALIDATION_ERROR", "Ошибка", "req-2")
        valid = HttpErrorResponse(
            400,
            "VALIDATION_ERROR",
            "Ошибка",
            "req-3",
            errors=(FieldError("query", "end_time", "Параметр передан несколько раз."),),
        )
        self.assertEqual(valid.to_dict()["errors"][0]["field"], "end_time")

        helper_err = map_exception_to_error(invalid_field("space_id"), correlation_id="req-4")
        helper_body = self._assert_openapi_error_contract(helper_err)
        self.assertEqual(helper_err.status_code, 400)
        self.assertEqual(helper_body["errors"][0]["field"], "/space_id")

    def test_write_http_error_sends_json_with_no_store_and_hides_sql(self) -> None:
        class _FakeHandler:
            def __init__(self) -> None:
                self.status = None
                self.sent_headers: dict[str, str] = {}
                self.wfile = BytesIO()
                self.logged: list[tuple] = []

            def send_response(self, code: int) -> None:
                self.status = code

            def send_header(self, key: str, value: str) -> None:
                self.sent_headers[key] = value

            def end_headers(self) -> None:
                pass

            def log_error(self, fmt: str, *args) -> None:
                self.logged.append((fmt, args))

        for exc, expected_status, expected_code in (
            (RouteNotFoundError(), 404, "NOT_FOUND"),
            (MethodNotAllowedError(), 405, "METHOD_NOT_ALLOWED"),
        ):
            with self.subTest(code=expected_code):
                handler = _FakeHandler()
                write_http_error(handler, exc, correlation_id="req-route")
                self.assertEqual(handler.status, expected_status)
                self.assertEqual(handler.sent_headers["Cache-Control"], "no-store")
                body = json.loads(handler.wfile.getvalue().decode("utf-8"))
                self.assertEqual(body["code"], expected_code)
                self.assertEqual(handler.logged, [])

        handler = _FakeHandler()
        err = write_http_error(
            handler,
            sqlite3.OperationalError("SELECT * FROM api_bookings"),
            correlation_id="req-db-fail",
        )
        raw = handler.wfile.getvalue().decode("utf-8")
        self.assertEqual(handler.status, 500)
        self.assertEqual(err.to_status_and_body()[0], 500)
        self.assertNotIn("SELECT", raw)
        self.assertNotIn("api_bookings", raw)
        self.assertEqual(len(handler.logged), 1)
