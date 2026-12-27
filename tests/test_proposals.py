"""Практика 8.4–8.5. Запросы идут через HTTP, данные хранятся в файловой БД."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
from shutil import copyfile
import sqlite3
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from campusspot.advisor import BookingAdvisorService, MockBookingAdvisorTool
from campusspot.conflict_check import ScheduleSlot
from campusspot.storage import DEFAULT_MIGRATIONS_DIR, apply_migrations_to_path, open_repository
from campusspot.tool_contract import ToolParams
from tests.http_helpers import BODY, HEADERS, request, running

ADMIN = {"X-User-Id": "operator-1", "X-User-Role": "admin"}
COMMENT = "Сверено с расписанием."


def proposal(port, job_id, method="POST", headers=ADMIN):
    return request(port, method, f"/jobs/{job_id}/proposal", None, headers)


def decide(port, job_id, proposal_id, decision="accept", comment=COMMENT, headers=ADMIN):
    return request(port, "POST", f"/jobs/{job_id}/proposal/decision",
                   {"proposal_id": proposal_id, "decision": decision, "comment": comment},
                   {**headers, "Content-Type": "application/json"})


def assert_error(response, status, code):
    actual, error = response
    assert (actual, error["code"]) == (status, code)
    assert error["correlation_id"]


def legacy_reads(port, job_id, headers=HEADERS):
    job = request(port, "GET", f"/jobs/{job_id}", headers=headers)
    result = request(port, "GET", f"/jobs/{job_id}/result", headers=headers)
    assert job[0] == result[0] == 200
    return job[1], result[1]


def test_migrate_completed_job_and_restart(tmp_path):
    db = tmp_path / "old.db"
    old = tmp_path / "migrations"
    old.mkdir()
    for name in ("001_initial_schema.sql", "002_seed_spaces.sql"):
        copyfile(DEFAULT_MIGRATIONS_DIR / name, old / name)

    with running(db, migrations_dir=old) as port:
        status, job = request(port)
        assert status == 201 and job["status"] == "CONFIRMED"
        job_id = job["job_id"]
        before = legacy_reads(port, job_id)
        assert before[0] == job and len(before[1]["checks"]) == 3

    assert apply_migrations_to_path(db) == ["003_job_proposals.sql"]
    with running(db) as port:
        assert legacy_reads(port, job_id) == before
        assert_error(proposal(port, job_id, "GET"), 404, "PROPOSAL_NOT_FOUND")
        status, pending = proposal(port, job_id)
        assert status == 201 and pending["operator_decision"] is None
        status, saved = decide(port, job_id, pending["proposal_id"])
        assert status == 200 and saved["agent_output"] == pending["agent_output"]

    with running(db) as port:
        assert proposal(port, job_id, "GET") == (200, saved)
        assert saved["operator_decision"]["comment"] == COMMENT
        assert legacy_reads(port, job_id) == before
        assert request(port) == (201, job)


@pytest.mark.parametrize("busy, choice, expected", [
    (False, "accept", "ACCEPTED"), (True, "reject", "REJECTED"),
])
def test_analysis_does_not_change_booking_or_repeat_schedule(tmp_path, busy, choice, expected):
    db = tmp_path / "booking.db"
    schedule = Mock()
    lesson = ScheduleSlot("ROOM-301", datetime(2030, 1, 1, 9, tzinfo=timezone.utc),
                          datetime(2030, 1, 1, 10, tzinfo=timezone.utc))
    schedule.get_slots_for_space.return_value = [lesson] if busy else []
    headers = {**HEADERS, "X-User-Role": "teacher"}
    tool = Mock(wraps=MockBookingAdvisorTool())
    with running(db, schedule=schedule, advisor=BookingAdvisorService(tool)) as port:
        status, created = request(port, body=dict(BODY, space_id="ROOM-301"), headers=headers)
        assert status == (409 if busy else 201)
        # При отказе клиент получает Error, идентификатор попытки остаётся у сервиса.
        job_id = open_repository(db).get_idempotency_record("alice", "booking-1").job_id
        before = legacy_reads(port, job_id, headers)
        assert before[0]["status"] == ("CANCELLED" if busy else "CONFIRMED")
        if busy:
            assert before[1]["checks"][-1]["code"] == created["code"] == "SPACE_UNAVAILABLE"
        tool.execute.assert_not_called()
        schedule.get_slots_for_space.assert_called_once_with("ROOM-301")

        status, pending = proposal(port, job_id)
        assert status == 201 and pending["status"] == "PENDING_DECISION"
        assert pending["operator_decision"] is None
        action = "offer_alternative_space" if busy else "no_action_needed"
        assert pending["agent_output"]["action"] == action
        assert proposal(port, job_id) == (200, pending)
        assert legacy_reads(port, job_id, headers) == before
        status, result = decide(port, job_id, pending["proposal_id"], choice)
        assert status == 200 and result["status"] == expected
        assert result["operator_decision"]["decision"] == choice
        assert proposal(port, job_id, "GET") == (200, result)
        assert legacy_reads(port, job_id, headers) == before
        tool.execute.assert_called_once()
        schedule.get_slots_for_space.assert_called_once_with("ROOM-301")


def test_reject_before_tool_and_restrict_access(tmp_path):
    db = tmp_path / "access.db"
    advisor = Mock()
    with running(db, advisor=advisor) as port:
        params = ToolParams("pending", "alice", "student", "CW-10", "coworking",
                            datetime(2030, 1, 1, 9, tzinfo=timezone.utc),
                            datetime(2030, 1, 1, 10, tzinfo=timezone.utc))
        open_repository(db).get_or_create(params)
        assert_error(proposal(port, "pending"), 409, "JOB_NOT_COMPLETED")
        for method in ("GET", "POST"):
            assert_error(proposal(port, "missing", method), 404, "JOB_NOT_FOUND")
        assert_error(decide(port, "missing", "unknown"), 404, "JOB_NOT_FOUND")
        job_id = request(port)[1]["job_id"]
        assert_error(decide(port, job_id, "unknown"), 404, "PROPOSAL_NOT_FOUND")
        for headers in (HEADERS, {}):
            for method in ("GET", "POST"):
                assert_error(proposal(port, job_id, method, headers), 403, "ACCESS_DENIED")
            assert_error(decide(port, job_id, "unknown", headers=headers), 403, "ACCESS_DENIED")
        advisor.analyze.assert_not_called()


def test_decision_is_bound_to_job_and_validated(tmp_path):
    with running(tmp_path / "db") as port:
        first = request(port)[1]["job_id"]
        second = request(port, body=dict(BODY, space_id="CW-11"),
                         headers={**HEADERS, "Idempotency-Key": "booking-2"})[1]["job_id"]
        pending = proposal(port, first)[1]
        other = proposal(port, second)[1]
        pid = pending["proposal_id"]
        assert_error(decide(port, second, pid), 404, "PROPOSAL_NOT_FOUND")
        url = f"/jobs/{first}/proposal/decision"
        headers = {**ADMIN, "Content-Type": "application/json"}
        base = {"proposal_id": pid, "decision": "accept"}
        for payload in (base, dict(base, comment=None), dict(base, comment=""),
                        dict(base, comment=" \t\n"), dict(base, comment="x" * 501),
                        dict(base, comment=COMMENT, decided_by="forged"),
                        dict(base, comment=COMMENT, decision="approve")):
            assert_error(request(port, "POST", url, payload, headers), 400, "VALIDATION_ERROR")
        assert proposal(port, first, "GET") == (200, pending)
        assert proposal(port, second, "GET") == (200, other)


def test_lost_response_exact_retry_and_conflicts(tmp_path):
    db = tmp_path / "db"
    with running(db) as port:
        job_id = request(port)[1]["job_id"]
        pid = proposal(port, job_id)[1]["proposal_id"]
        # Закрываем соединение после заголовков, не читая тело с решением и временем.
        payload = {"proposal_id": pid, "decision": "accept", "comment": COMMENT}
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
            client.request("POST", f"/jobs/{job_id}/proposal/decision", json.dumps(payload),
                           {**ADMIN, "Content-Type": "application/json"})
            client.getresponse().close()
        with closing(sqlite3.connect(db)) as conn:
            timestamp, = conn.execute("SELECT decided_at FROM proposal_decisions").fetchone()

    with running(db) as port:
        status, saved = decide(port, job_id, pid)
        assert status == 200
        assert saved["operator_decision"] == {
            "decision": "accept", "comment": COMMENT, "decided_by": ADMIN["X-User-Id"],
            "decided_at": timestamp,
        }
        assert datetime.fromisoformat(timestamp.replace("Z", "+00:00")).tzinfo == timezone.utc
        assert decide(port, job_id, pid, headers={**ADMIN, "X-User-Id": "operator-2"}) == (200, saved)
        assert_error(decide(port, job_id, pid, "reject"), 409, "DECISION_CONFLICT")
        assert_error(decide(port, job_id, pid, comment=COMMENT + " "), 409, "DECISION_CONFLICT")
        assert proposal(port, job_id, "GET") == (200, saved)


def test_concurrent_analysis_returns_same_saved_advice(tmp_path):
    db = tmp_path / "analysis.db"
    barrier = Barrier(2)

    class RacingTool(MockBookingAdvisorTool):
        def execute(self, params):
            result = super().execute(params)
            # Оба запроса прошли чтение до первой вставки, ответы агентов различаются.
            number = barrier.wait(timeout=5)
            return replace(result, details=dict(result.details, reason=f"Проверка {number}", confidence=1))

    advisor = BookingAdvisorService(RacingTool(), timeout_seconds=6)
    with running(db, advisor=advisor) as a, running(db, advisor=advisor) as b:
        job_id = request(a)[1]["job_id"]
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(lambda port: proposal(port, job_id), (a, b))
        assert {first[0], second[0]} == {200, 201}
        assert first[1] == second[1]
        assert first[1]["agent_output"]["confidence"] == 1
        assert first[1]["status"] == "PENDING_DECISION" and first[1]["operator_decision"] is None
        assert proposal(b, job_id, "GET") == (200, first[1])


def test_opposite_decisions_have_one_winner(tmp_path):
    db = tmp_path / "decisions.db"
    barrier = Barrier(2)
    with running(db) as a, running(db) as b:
        job_id = request(a)[1]["job_id"]
        pid = proposal(a, job_id)[1]["proposal_id"]

        def submit(port, operator, choice):
            barrier.wait(timeout=5)
            return decide(port, job_id, pid, choice, operator, {**ADMIN, "X-User-Id": operator})

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(submit, (a, b), ("op-a", "op-b"), ("accept", "reject")))
        winner, loser = sorted(results, key=lambda response: response[0])
        assert winner[0] == 200
        assert_error(loser, 409, "DECISION_CONFLICT")
        saved = winner[1]["operator_decision"]
        expected = ("op-a", "accept") if winner == results[0] else ("op-b", "reject")
        assert (saved["decided_by"], saved["decision"]) == expected
        assert saved["comment"] == expected[0]
        assert proposal(b, job_id, "GET") == winner


@pytest.mark.parametrize("fault", ["timeout", "action", "evidence", "confidence", "decision"])
def test_invalid_advice_is_not_saved_and_can_be_retried(tmp_path, fault):
    db = tmp_path / "failure.db"
    release = Event()

    class FaultyTool(MockBookingAdvisorTool):
        def execute(self, params):
            result = super().execute(params)
            if fault == "timeout":
                release.wait(timeout=2)
                return result
            bad = {
                "action": "book_again",
                "evidence": [{"field": "space_id", "value": "invented"}],
                "confidence": 1.01,
                "decision": "accept",
            }
            return replace(result, details={**result.details, fault: bad[fault]})

    advisor = BookingAdvisorService(FaultyTool(), timeout_seconds=0.1 if fault == "timeout" else 2)
    with running(db, advisor=advisor) as port:
        job_id = request(port)[1]["job_id"]
        before = legacy_reads(port, job_id)
        try:
            response = proposal(port, job_id)
        finally:
            release.set()
        if fault == "timeout":
            assert_error(response, 504, "ADVISOR_TIMEOUT")
        else:
            assert_error(response, 502, "ADVISOR_INVALID_RESPONSE")
        assert_error(proposal(port, job_id, "GET"), 404, "PROPOSAL_NOT_FOUND")
        assert_error(decide(port, job_id, "unknown"), 404, "PROPOSAL_NOT_FOUND")
        assert legacy_reads(port, job_id) == before

    with running(db) as port:
        status, recovered = proposal(port, job_id)
        assert status == 201 and recovered["operator_decision"] is None
        assert proposal(port, job_id, "GET") == (200, recovered)
