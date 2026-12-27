"""Application operations for the public booking API."""
from datetime import datetime, timezone
import logging
import re
from uuid import uuid4

from .access_rights import AccessRightsTool
from .advisor import (
    ADVISOR_TOOL_NAME, COMPLETED_JOB_STATUSES, BookingAdvisorService,
    JobNotCompletedError, MockBookingAdvisorTool,
)
from .api.errors import (
    DecisionConflictError, ProposalNotFoundError,
    ExternalScheduleTimeoutError, ExternalScheduleUnavailableError, GatewayContextError,
    JobNotFoundError, SpaceNotFoundError, invalid_field, map_tool_result_to_error,
)
from .observability import emit_event, get_correlation_id, set_job_id
from .registry import Registry
from .storage import compute_payload_hash, open_repository
from .storage.repository import SqlBookingService

TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")


class ServerClock:
    def now(self):
        return datetime.now(timezone.utc)


class UnconfiguredSchedule:
    def get_slots_for_space(self, space_id):
        raise ExternalScheduleUnavailableError()


def parse_body(body):
    if not isinstance(body, dict):
        raise invalid_field("")
    for name in body:
        if name not in {"space_id", "start_time", "end_time"}:
            raise invalid_field("/" + name.replace("~", "~0").replace("/", "~1"))
    space = body.get("space_id")
    if not isinstance(space, str) or not space.strip() or len(space) > 128:
        raise invalid_field("/space_id")
    parsed = {"space_id": space}
    for field in ("start_time", "end_time"):
        value = body.get(field)
        if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
            raise invalid_field("/" + field)
        try:
            parsed[field] = datetime.fromisoformat(value.upper().replace("Z", "+00:00")).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            raise invalid_field("/" + field) from None
    if parsed["end_time"] <= parsed["start_time"]:
        raise invalid_field("/end_time")
    return parsed


def job_body(job):
    return {"job_id": job.job_id, "space_id": job.params.space_id,
            "start_time": job.params.start_time.isoformat(),
            "end_time": job.params.end_time.isoformat(), "status": job.status}


def parse_decision(body):
    if not isinstance(body, dict):
        raise invalid_field("")
    for field in body:
        if field not in {"proposal_id", "decision", "comment"}:
            raise invalid_field("/" + field.replace("~", "~0").replace("/", "~1"))
    # Проверяем пробелы без нормализации: при повторе сравнивается точный комментарий.
    # NUL и одиночные суррогаты не представимы в PostgreSQL TEXT с кодировкой UTF-8.
    for field, limit in (("proposal_id", 128), ("comment", 500)):
        value = body.get(field)
        if (not isinstance(value, str) or not value.strip() or len(value) > limit
                or re.search(r"[\x00\ud800-\udfff]", value)):
            raise invalid_field("/" + field)
    if body.get("decision") not in ("accept", "reject"):
        raise invalid_field("/decision")
    return body


class BookingAPI:
    def __init__(self, db_path, *, clock=None, schedule=None, advisor=None):
        self.store = open_repository(db_path)
        if advisor is None:
            registry = Registry({ADVISOR_TOOL_NAME: MockBookingAdvisorTool()})
            advisor = BookingAdvisorService(registry.resolve(ADVISOR_TOOL_NAME))
        self.advisor = advisor
        self.service = SqlBookingService(
            self.store, clock or ServerClock(), schedule=schedule or UnconfiguredSchedule()
        )

    def create(self, user, role, key, body):
        fields = parse_body(body)
        fingerprint = compute_payload_hash("create_job", fields)
        correlation_id = get_correlation_id()

        def create_job():
            space = self.store.get_space(fields["space_id"])
            if space is None:
                raise SpaceNotFoundError()
            job_id = uuid4().hex
            set_job_id(job_id)
            try:
                job = self.service.create(dict(fields, job_id=job_id, user_id=user,
                                               role=role, space_category=space.category))
            except TimeoutError as exc:
                raise ExternalScheduleTimeoutError() from exc
            if job.status == "CONFIRMED":
                return job.job_id, 201, job_body(job)
            error = map_tool_result_to_error(job.history[-1], correlation_id=correlation_id)
            return job.job_id, error.status_code, error.to_dict()

        def authorize_replay(record):
            if record.operation != "create_job":
                return
            saved = self.store.get_for_user(record.job_id, user)
            space = self.store.get_space(saved.params.space_id) if saved else None
            if space and AccessRightsTool.allows(role, space.category):
                return
            if record.response_status == 403 and record.payload_hash == fingerprint:
                return
            raise GatewayContextError()

        record, replayed = self.store.execute_idempotent(
            user_id=user, idempotency_key=key, operation="create_job", payload_hash=fingerprint,
            action=create_job, authorize_replay=authorize_replay,
        )
        if record.job_id is not None:
            set_job_id(record.job_id)
        if replayed:
            emit_event(
                "job_replayed",
                level=logging.INFO,
                component="job_api",
                operation="create_job",
                job_id=record.job_id,
                outcome="replayed",
                http_status=record.response_status,
            )
        return record.response_status, record.response_body

    def read(self, user, job_id, *, result=False):
        operation = "read_job_result" if result else "read_job"
        job = self.store.get_for_user(job_id, user)
        if job is None:
            emit_event(
                "job_read",
                level=logging.WARNING,
                component="job_api",
                operation=operation,
                outcome="not_found",
                error_code="JOB_NOT_FOUND",
            )
            raise JobNotFoundError()
        set_job_id(job.job_id)
        emit_event(
            "job_read",
            level=logging.INFO,
            component="job_api",
            operation=operation,
            job_id=job.job_id,
            status=job.status,
            outcome="ok",
        )
        if result:
            checks = [{"tool": item.tool_name, "passed": item.passed, "code": item.error_code}
                      for item in job.history]
            return 200, {"job_id": job_id, "status": job.status, "checks": checks}
        return 200, job_body(job)

    def _operator_job(self, context, job_id):
        if context.role != "admin":
            raise GatewayContextError()
        job = self.store.get(job_id)
        if job is None:
            raise JobNotFoundError()
        set_job_id(job_id)
        return job

    def analyze(self, context, job_id):
        job = self._operator_job(context, job_id)
        if job.status not in COMPLETED_JOB_STATUSES:
            raise JobNotCompletedError()
        record = self.store.get_proposal(job_id)
        created = False
        if record is None:
            # Не удерживаем блокировку записи БД во время вызова Tool.
            advice = self.advisor.analyze(job)
            record, created = self.store.save_proposal(job_id, advice)
        emit_event("job_proposal", component="job_api", operation="analyze_job",
                   job_id=job_id, proposal_id=record["proposal_id"],
                   outcome="created" if created else "replayed")
        return (201 if created else 200), record

    def read_proposal(self, context, job_id):
        self._operator_job(context, job_id)
        record = self.store.get_proposal(job_id)
        if record is None:
            raise ProposalNotFoundError()
        return 200, record

    def decide(self, context, job_id, body):
        self._operator_job(context, job_id)
        fields = parse_decision(body)
        record = self.store.save_decision(job_id, decided_by=context.user_id, **fields)
        if record is None:
            raise ProposalNotFoundError()
        saved = record["operator_decision"]
        if saved["decision"] != fields["decision"] or saved["comment"] != fields["comment"]:
            raise DecisionConflictError()
        emit_event("proposal_decision", component="job_api", operation="decide_job_proposal",
                   job_id=job_id, proposal_id=record["proposal_id"], outcome=saved["decision"])
        return 200, record
