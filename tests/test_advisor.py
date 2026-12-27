"""Автотесты пункта 8.3: mock-агент, контекст и проверка ответа Tool."""

from datetime import datetime, timezone
import threading
import time

import pytest

from campusspot.advisor import (
    ADVISOR_CONTEXT_FIELDS,
    AdvisorTimeoutError,
    BookingAdvisorService,
    InvalidAdvisorResponse,
    JobNotCompletedError,
    MockBookingAdvisorTool,
    build_advisor_context,
    build_advisor_params,
    call_advisor_tool,
    validate_agent_advice,
)
from campusspot.booking import BookingService
from campusspot.job import Job
from campusspot.limit_check import FixedClock
from campusspot.observability import (
    get_correlation_id,
    get_job_id,
    job_context,
    request_context,
)
from campusspot.tool_contract import ToolParams, ToolResult


NOW = datetime(2029, 1, 1, tzinfo=timezone.utc)
START = datetime(2030, 1, 1, 9, tzinfo=timezone.utc)
END = datetime(2030, 1, 1, 10, tzinfo=timezone.utc)


def make_params(**overrides):
    fields = {
        "job_id": "job-advisor-1",
        "user_id": "alice-secret-user",
        "role": "teacher",
        "space_id": "ROOM-301",
        "space_category": "classroom",
        "start_time": START,
        "end_time": END,
        "extra": {"note": "не должно попасть агенту", "api_key": "top-secret"},
    }
    fields.update(overrides)
    return ToolParams(**fields)


def finished_job(status="CONFIRMED", checks=(), **overrides):
    job = Job(make_params(**overrides), required_checks=("access_rights",))
    if status == "CONFIRMED":
        passed = checks or (ToolResult(passed=True, tool_name="access_rights"),)
        job.transition("CONFIRMED", checks=passed)
    elif status == "CANCELLED":
        job.transition("CANCELLED", checks=checks)
    return job


def valid_context(**overrides):
    fields = {
        "job_id": "job-402",
        "job_status": "CANCELLED",
        "space_id": "ROOM-301",
        "space_category": "classroom",
        "role": "teacher",
        "start_time": "2030-01-01T09:00:00+00:00",
        "end_time": "2030-01-01T10:00:00+00:00",
        "failed_tool": "conflict_check",
        "error_code": "SPACE_UNAVAILABLE",
        "checks_passed": 2,
        "checks_total": 3,
    }
    fields.update(overrides)
    return fields


def valid_advice(**overrides):
    advice = {
        "action": "offer_alternative_space",
        "reason": "Аудитория занята на выбранный интервал.",
        "evidence": [{"field": "error_code", "value": "SPACE_UNAVAILABLE"}],
        "confidence": 0.85,
    }
    advice.update(overrides)
    return advice


# --- Построение безопасного контекста ---


def test_context_contains_only_whitelisted_fields():
    job = finished_job()
    context = build_advisor_context(job)
    assert set(context) == set(ADVISOR_CONTEXT_FIELDS)
    assert "user_id" not in context
    assert "alice-secret-user" not in context.values()
    assert "top-secret" not in str(context)
    assert "не должно попасть агенту" not in str(context)


def test_advisor_params_redact_user_id():
    params = build_advisor_params(finished_job())
    assert params.user_id == "redacted"
    assert set(params.extra["advisor_context"]) == set(ADVISOR_CONTEXT_FIELDS)


def test_context_reflects_failure_and_counts():
    checks = (
        ToolResult(passed=True, tool_name="access_rights"),
        ToolResult(
            passed=False,
            tool_name="conflict_check",
            error_code="SPACE_UNAVAILABLE",
            message="занято",
        ),
    )
    context = build_advisor_context(finished_job("CANCELLED", checks))
    assert context["job_status"] == "CANCELLED"
    assert context["failed_tool"] == "conflict_check"
    assert context["error_code"] == "SPACE_UNAVAILABLE"
    assert context["checks_passed"] == 1
    assert context["checks_total"] == 2
    assert context["start_time"] == START.isoformat()


def test_context_success_has_no_failure():
    context = build_advisor_context(finished_job())
    assert context["failed_tool"] is None
    assert context["error_code"] is None
    assert context["checks_passed"] == context["checks_total"] == 1


# --- Mock-агент по контракту Tool ---


@pytest.mark.parametrize(
    "error_code,action",
    [
        ("SPACE_UNAVAILABLE", "offer_alternative_space"),
        ("SPACE_UNAVAILABLE_DUE_TO_MAINTENANCE", "offer_alternative_space"),
        ("EXTERNAL_SCHEDULE_TIMEOUT", "verify_external_schedule"),
        ("EXTERNAL_SCHEDULE_UNAVAILABLE", "verify_external_schedule"),
        ("ACCESS_DENIED", "explain_access_policy"),
        ("BOOKING_LIMIT_EXCEEDED", "explain_access_policy"),
        ("INVALID_NEW_TIME", "explain_access_policy"),
        ("SOMETHING_ELSE", "manual_review"),
    ],
)
def test_mock_tool_maps_error_codes(error_code, action):
    tool = MockBookingAdvisorTool()
    params = build_advisor_params(
        finished_job(
            "CANCELLED",
            (ToolResult(passed=False, tool_name="conflict_check", error_code=error_code),),
        )
    )
    result = tool.execute(params)
    assert result.passed and result.tool_name == "booking_advisor"
    advice = validate_agent_advice(result.details, params.extra["advisor_context"])
    assert advice.action == action


def test_mock_tool_success_and_review_paths():
    tool = MockBookingAdvisorTool()
    confirmed = tool.execute(build_advisor_params(finished_job()))
    assert confirmed.details["action"] == "no_action_needed"

    cancelled = tool.execute(build_advisor_params(finished_job("CANCELLED")))
    assert cancelled.details["action"] == "manual_review"
    assert cancelled.details["evidence"] == [{"field": "job_status", "value": "CANCELLED"}]


def test_mock_tool_registered_in_registry():
    from campusspot.registry import Registry

    registry = Registry({"booking_advisor": MockBookingAdvisorTool()})
    tool = registry.resolve("booking_advisor")
    assert tool.name == "booking_advisor"
    assert tool.execute(build_advisor_params(finished_job())).passed


def test_mock_tool_without_context_fails():
    result = MockBookingAdvisorTool().execute(make_params())
    assert not result.passed
    assert result.error_code == "ADVISOR_INVALID_RESPONSE"


# --- Валидатор ответа агента ---


def test_validate_accepts_valid_advice():
    advice = validate_agent_advice(valid_advice(), valid_context())
    assert advice.action == "offer_alternative_space"
    assert advice.confidence == 0.85
    assert advice.to_dict()["evidence"] == [
        {"field": "error_code", "value": "SPACE_UNAVAILABLE"}
    ]


@pytest.mark.parametrize("confidence", [0, 0.0, 1, 1.0])
def test_validate_accepts_confidence_bounds(confidence):
    assert validate_agent_advice(valid_advice(confidence=confidence), valid_context())


@pytest.mark.parametrize(
    "advice",
    [
        pytest.param(valid_advice(action="delete_booking"), id="unknown-action"),
        pytest.param(valid_advice(reason="   "), id="blank-reason"),
        pytest.param(valid_advice(reason=""), id="empty-reason"),
        pytest.param(valid_advice(reason="x" * 501), id="reason-too-long"),
        pytest.param(valid_advice(confidence=1.01), id="confidence-above-1"),
        pytest.param(valid_advice(confidence=-0.1), id="confidence-below-0"),
        pytest.param(valid_advice(confidence=float("nan")), id="confidence-nan"),
        pytest.param(valid_advice(confidence=float("inf")), id="confidence-inf"),
        pytest.param(valid_advice(confidence=True), id="confidence-bool"),
        pytest.param(valid_advice(confidence="0.9"), id="confidence-string"),
        pytest.param(valid_advice(evidence=[]), id="evidence-empty"),
        pytest.param(
            valid_advice(evidence=[{"field": "error_code", "value": "SPACE_FREE"}]),
            id="evidence-fabricated",
        ),
        pytest.param(
            valid_advice(evidence=[{"field": "user_id", "value": "alice-secret-user"}]),
            id="evidence-outside-context",
        ),
        pytest.param(
            valid_advice(evidence=[{"field": "checks_passed", "value": True}]),
            id="evidence-bool-mismatch",
        ),
        pytest.param(
            valid_advice(evidence=[{"field": "checks_passed", "value": 2.0}]),
            id="evidence-float-mismatch",
        ),
        pytest.param(
            valid_advice(
                evidence=[{"field": "error_code", "value": "SPACE_UNAVAILABLE", "note": "x"}]
            ),
            id="evidence-extra-field",
        ),
        pytest.param({"action": "manual_review"}, id="missing-fields"),
        pytest.param("not-an-object", id="not-an-object"),
        pytest.param(None, id="none"),
    ],
)
def test_validate_rejects_invalid_advice(advice):
    with pytest.raises(InvalidAdvisorResponse):
        validate_agent_advice(advice, valid_context())


@pytest.mark.parametrize(
    "forbidden",
    [
        {"decision": "accept"},
        {"operator_decision": "accept"},
        {"comment": "подтверждаю автоматически"},
        {"auto_approve": True},
        {"status": "CONFIRMED"},
        {"job_status": "CANCELLED"},
    ],
)
def test_validate_rejects_operator_decision_injection(forbidden):
    advice = valid_advice(**forbidden)
    with pytest.raises(InvalidAdvisorResponse):
        validate_agent_advice(advice, valid_context())


# --- Сервис анализа: таймаут, статус, падение и подмена ---


class StubTool:
    name = "booking_advisor"

    def __init__(self, result=None, *, error=None, delay=0.0):
        self._result = result
        self._error = error
        self._delay = delay
        self.calls = 0
        self.seen_params = None

    def execute(self, params):
        self.calls += 1
        self.seen_params = params
        if self._delay:
            time.sleep(self._delay)
        if self._error is not None:
            raise self._error
        return self._result


def ok_result(details=None):
    return ToolResult(
        passed=True,
        tool_name="booking_advisor",
        details=details if details is not None else valid_advice(),
    )


def test_service_returns_validated_advice():
    job = finished_job(
        "CANCELLED",
        (ToolResult(passed=False, tool_name="conflict_check", error_code="SPACE_UNAVAILABLE"),),
    )
    tool = StubTool(
        ToolResult(
            passed=True,
            tool_name="booking_advisor",
            details=valid_advice(
                evidence=[
                    {"field": "error_code", "value": "SPACE_UNAVAILABLE"},
                    {"field": "checks_passed", "value": 0},
                ]
            ),
        )
    )
    advice = BookingAdvisorService(tool).analyze(job)
    assert advice.action == "offer_alternative_space"
    assert tool.seen_params.user_id == "redacted"


def test_service_rejects_in_progress_job_before_calling_tool():
    in_progress_job = Job(make_params(), required_checks=("access_rights",))
    assert in_progress_job.status == "REQUESTED"
    tool = StubTool(ok_result())

    with pytest.raises(JobNotCompletedError) as exc_info:
        BookingAdvisorService(tool).analyze(in_progress_job)

    assert exc_info.value.code == "JOB_NOT_COMPLETED"
    assert tool.calls == 0


@pytest.mark.parametrize("bad_timeout", [0, -0.5, float("nan"), float("inf"), True])
def test_invalid_timeout_raises_value_error(bad_timeout):
    tool = MockBookingAdvisorTool()
    with pytest.raises(ValueError):
        BookingAdvisorService(tool, timeout_seconds=bad_timeout)
    with pytest.raises(ValueError):
        call_advisor_tool(tool, build_advisor_params(finished_job()), timeout_seconds=bad_timeout)


def test_service_timeout_then_retry_succeeds():
    job = finished_job()
    slow = StubTool(ok_result(), delay=0.6)
    service = BookingAdvisorService(slow, timeout_seconds=0.05)
    with pytest.raises(AdvisorTimeoutError):
        service.analyze(job)

    fast = StubTool(
        ok_result(
            valid_advice(
                action="no_action_needed",
                evidence=[{"field": "job_status", "value": "CONFIRMED"}],
            )
        )
    )
    advice = BookingAdvisorService(fast, timeout_seconds=1.0).analyze(job)
    assert advice.action == "no_action_needed"


def test_service_rejects_failed_and_crashing_tool():
    job = finished_job()
    failed = StubTool(
        ToolResult(passed=False, tool_name="booking_advisor", error_code="ADVISOR_TIMEOUT")
    )
    with pytest.raises(InvalidAdvisorResponse):
        BookingAdvisorService(failed).analyze(job)

    crashing = StubTool(error=RuntimeError("boom"))
    with pytest.raises(InvalidAdvisorResponse):
        BookingAdvisorService(crashing).analyze(job)


def test_service_rejects_auto_confirm_injection():
    job = finished_job()
    tool = StubTool(ok_result(valid_advice(decision="accept", auto_approve=True)))
    with pytest.raises(InvalidAdvisorResponse):
        BookingAdvisorService(tool).analyze(job)


def test_analysis_does_not_change_job():
    service = BookingService(FixedClock(NOW))
    job = service.create(
        {
            "job_id": "job-advisor-real",
            "user_id": "alice-secret-user",
            "role": "student",
            "space_id": "CW-10",
            "space_category": "coworking",
            "start_time": START,
            "end_time": END,
        }
    )
    assert job.status == "CONFIRMED"
    before = (job.status, job.history)
    advice = BookingAdvisorService(MockBookingAdvisorTool()).analyze(job)
    assert advice.action == "no_action_needed"
    assert (job.status, job.history) == before


def test_timeout_does_not_block_forever():
    release = threading.Event()

    class BlockingTool:
        name = "booking_advisor"

        def execute(self, params):
            release.wait(timeout=5)
            return ok_result()

    started = time.monotonic()
    try:
        with pytest.raises(AdvisorTimeoutError):
            BookingAdvisorService(BlockingTool(), timeout_seconds=0.05).analyze(finished_job())
        elapsed = time.monotonic() - started
        assert elapsed < 0.5
    finally:
        release.set()


def test_call_advisor_tool_preserves_observability_context():
    seen: dict[str, str | None] = {}

    class ContextCheckingTool:
        name = "booking_advisor"

        def execute(self, params):
            seen["correlation_id"] = get_correlation_id()
            seen["job_id"] = get_job_id()
            return ok_result(
                valid_advice(
                    action="no_action_needed",
                    evidence=[{"field": "job_status", "value": "CONFIRMED"}],
                )
            )

    job = finished_job()
    with request_context("req-advisor-ctx"), job_context(job.job_id):
        advice = BookingAdvisorService(ContextCheckingTool()).analyze(job)

    assert advice.action == "no_action_needed"
    assert seen == {"correlation_id": "req-advisor-ctx", "job_id": job.job_id}
