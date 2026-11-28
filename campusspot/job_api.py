"""Application operations for the public booking API."""
from datetime import datetime, timezone
import json
import re
from uuid import uuid4

from .access_rights import AccessRightsTool
from .booking import BOOKING_CHECKS
from .conflict_check import ConflictCheckTool
from .dispatcher import Dispatcher, creation_params
from .job import Job
from .limit_check import LimitCheckTool
from .registry import Registry

ROLES = {"student", "group_lead", "teacher", "special_staff", "admin"}
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")
SPACES = {"CW-10": "coworking", "CW-11": "coworking", "PZ-01": "project_zone",
          "ROOM-301": "classroom", "ROOM-204": "classroom", "LAB-01": "lab",
          "HALL-700": "conference_hall"}


class ApiError(Exception):
    def __init__(self, status, code, message, *, field=None, location="body"):
        super().__init__(message)
        self.status = status
        self.body = {"code": code, "message": message, "correlation_id": uuid4().hex}
        if field is not None:
            self.body["errors"] = [{"in": location, "field": field, "message": message}]


def invalid(field, location="body"):
    return ApiError(400, "VALIDATION_ERROR", "Недопустимое значение поля.",
                    field=field, location=location)


class ServerClock:
    def now(self):
        return datetime.now(timezone.utc)


class ScheduleUnavailable(Exception):
    code = "EXTERNAL_SCHEDULE_UNAVAILABLE"


class UnconfiguredSchedule:
    def get_slots_for_space(self, space_id):
        raise ScheduleUnavailable()


def parse_body(body):
    if not isinstance(body, dict):
        raise invalid("")
    for name in body:
        if name not in {"space_id", "start_time", "end_time"}:
            raise invalid("/" + name.replace("~", "~0").replace("/", "~1"))
    space = body.get("space_id")
    if not isinstance(space, str) or not space.strip() or len(space) > 128:
        raise invalid("/space_id")
    parsed = {"space_id": space}
    for field in ("start_time", "end_time"):
        value = body.get(field)
        if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
            raise invalid("/" + field)
        try:
            parsed[field] = datetime.fromisoformat(value.upper().replace("Z", "+00:00")).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            raise invalid("/" + field) from None
    if parsed["end_time"] <= parsed["start_time"]:
        raise invalid("/end_time")
    return parsed


class BookingAPI:
    def __init__(self, store, *, clock=None, schedule=None, spaces=None):
        self.store = store
        self.clock = clock or ServerClock()
        self.schedule = schedule or UnconfiguredSchedule()
        self.spaces = SPACES if spaces is None else spaces

    def create(self, user, role, key, body):
        fields = parse_body(body)
        space = fields["space_id"]
        category = self.spaces.get(space)
        fingerprint = json.dumps([space, fields["start_time"].isoformat(), fields["end_time"].isoformat()])
        with self.store.transaction() as txn:
            saved = txn.previous(user, key)
            if saved:
                # Check current permissions before revealing an old booking or key conflict.
                if not AccessRightsTool.allows(role, self.spaces.get(saved["space_id"])):
                    if saved["response_status"] == 403 and saved["fingerprint"] == fingerprint:
                        return 403, json.loads(saved["response_body"])
                    raise ApiError(403, "ACCESS_DENIED", "Бронирование этой категории недоступно.")
                if saved["fingerprint"] != fingerprint:
                    raise ApiError(409, "IDEMPOTENCY_KEY_PAYLOAD_MISMATCH", "Ключ использован для другого запроса.")
                return saved["response_status"], json.loads(saved["response_body"])
            if category is None:
                raise ApiError(404, "SPACE_NOT_FOUND", "Помещение не найдено.")
            fields.update(job_id=uuid4().hex, user_id=user, role=role, space_category=category)
            registry = Registry({"access_rights": AccessRightsTool(),
                                 "limit_check": LimitCheckTool(self.clock, txn),
                                 "conflict_check": ConflictCheckTool(booking_source=txn, schedule_source=self.schedule)})
            job = Job(creation_params(fields), required_checks=BOOKING_CHECKS)
            try:
                Dispatcher(registry.resolve, BOOKING_CHECKS).create(fields, lambda params: job)
            except (TimeoutError, ScheduleUnavailable):
                error = ApiError(503, "EXTERNAL_SCHEDULE_UNAVAILABLE", "Учебное расписание недоступно.")
                response = error.status, error.body
                txn.save(job, None, fingerprint, response)
                return response
            response = self._outcome(job)
            txn.save(job, key, fingerprint, response)
            return response

    @staticmethod
    def _outcome(job):
        if job.status == "CONFIRMED":
            return 201, {"job_id": job.job_id, "space_id": job.params.space_id,
                         "start_time": job.params.start_time.isoformat(),
                         "end_time": job.params.end_time.isoformat(), "status": job.status}
        failure = job.history[-1]
        statuses = {"ACCESS_DENIED": 403, "SPACE_UNAVAILABLE": 409,
                    "INVALID_NEW_TIME": 422, "BOOKING_LIMIT_EXCEEDED": 422}
        field = "/start_time" if failure.error_code == "INVALID_NEW_TIME" else None
        error = ApiError(statuses[failure.error_code], failure.error_code, failure.message, field=field)
        return error.status, error.body

    def read(self, user, job_id, *, result=False):
        row = self.store.owned(user, job_id)
        if row is None:
            raise ApiError(404, "JOB_NOT_FOUND", "Бронь не найдена.")
        if result:
            return 200, {"job_id": job_id, "status": row["status"], "checks": json.loads(row["checks"])}
        return 200, {field: row[field] for field in ("job_id", "space_id", "start_time", "end_time", "status")}
