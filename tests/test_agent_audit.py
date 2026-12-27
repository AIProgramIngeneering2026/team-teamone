"""Проверка журнала P8 отдельно и вместе с HTTP API предложений."""
from dataclasses import replace
from importlib.util import find_spec
import json

import pytest

from campusspot.observability import emit_event, request_context
from tests.test_observability import _capture_json_logs


def check_trace(logs, job_id, proposal_id):
    events = [e for e in logs.events if e["event"] in {
        "advisor_analysis_failed", "job_proposal", "proposal_decision"
    }]
    failure, analysis, decision = events
    assert [e["correlation_id"] for e in events] == ["req-bad", "req-analysis", "req-decision"]
    assert all(e["job_id"] == job_id for e in events)
    assert failure["error_code"] == "ADVISOR_INVALID_RESPONSE"
    assert failure["validation_reason"] == "confidence_out_of_range"
    assert "proposal_id" not in failure
    assert analysis["proposal_id"] == decision["proposal_id"] == proposal_id
    assert analysis["outcome"] == "created"
    assert decision["outcome"] == "accept"
    assert "PRIVATE" not in "\n".join(logs.raw_lines)
    for event in events:
        print(json.dumps(event, ensure_ascii=False))


def test_mock_audit_events():
    """На main без API предложений проверяем контракт событий независимо."""
    with _capture_json_logs() as logs:
        with request_context("req-bad"):
            emit_event("advisor_analysis_failed", component="advisor", operation="analyze_job",
                       job_id="job-1", error_code="ADVISOR_INVALID_RESPONSE",
                       validation_reason="уверенность агента вне диапазона [0, 1]",
                       evidence=["PRIVATE"])
        with request_context("req-analysis"):
            emit_event("job_proposal", component="job_api", operation="analyze_job",
                       job_id="job-1", proposal_id="prop-1", outcome="created",
                       reason="PRIVATE", document="PRIVATE")
        with request_context("req-decision"):
            emit_event("proposal_decision", component="job_api", operation="decide_job_proposal",
                       job_id="job-1", proposal_id="prop-1", outcome="accept",
                       comment="PRIVATE", token="PRIVATE")
    check_trace(logs, "job-1", "prop-1")


@pytest.mark.parametrize("reason, expected", [
    ("недопустимые поля ответа агента: PRIVATE", "unexpected_fields"),
    ("PRIVATE", "invalid_response"),
])
def test_untrusted_validation_reason(reason, expected):
    with _capture_json_logs() as logs:
        emit_event("advisor_analysis_failed", component="advisor", operation="analyze_job",
                   validation_reason=reason, details={"PRIVATE": "PRIVATE"})
    assert logs.events[0]["validation_reason"] == expected
    assert "PRIVATE" not in logs.raw_lines[0]


@pytest.mark.skipif(find_spec("tests.http_helpers") is None, reason="HTTP API предложений из 8.4 ещё не подключён")
def test_mock_http_audit(tmp_path, capsys):
    from campusspot.advisor import BookingAdvisorService, MockBookingAdvisorTool
    from tests.http_helpers import request, running

    class BadConfidence(MockBookingAdvisorTool):
        def execute(self, params):
            result = super().execute(params)
            return replace(result, details=dict(result.details, confidence=1.01, reason="PRIVATE"))

    db = tmp_path / "demo.db"
    admin = {"X-User-Id": "operator-1", "X-User-Role": "admin", "Cookie": "PRIVATE"}
    with _capture_json_logs() as logs:
        with running(db, advisor=BookingAdvisorService(BadConfidence())) as port:
            job_id = request(port)[1]["job_id"]
            path = f"/jobs/{job_id}/proposal"
            status, _ = request(port, "POST", path + "?token=PRIVATE", None,
                                {**admin, "X-Correlation-ID": "req-bad"})
            assert status == 502

        # В той же базе повторяем анализ штатным mock после исправления ответа.
        with running(db) as port:
            status, proposal = request(port, "POST", path, None,
                                       {**admin, "X-Correlation-ID": "req-analysis"})
            assert status == 201
            proposal_id = proposal["proposal_id"]
            status, _ = request(port, "POST", path + "/decision",
                                {"proposal_id": proposal_id, "decision": "accept", "comment": "PRIVATE"},
                                {**admin, "Content-Type": "application/json",
                                 "X-Correlation-ID": "req-decision"})
            assert status == 200
    assert "PRIVATE" not in capsys.readouterr().err
    check_trace(logs, job_id, proposal_id)
