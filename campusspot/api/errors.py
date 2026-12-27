"""Единый формат ошибок HTTP API CampusSpot по docs/api/openapi.yaml (INF-04)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import json
import re
from typing import Any, Literal
from uuid import uuid4

from ..advisor import AdvisorTimeoutError, InvalidAdvisorResponse, JobNotCompletedError
from ..dispatcher import DispatchInProgress, PayloadMismatch, SlotConflict, ValidationError
from ..job import AccessDenied, CheckInWindowClosed, InvalidStateTransition
from ..registry import UnknownOperation
from ..tool_contract import ToolResult


FieldLocation = Literal["body", "query", "path", "header"]

JSON_BODY_MAX_BYTES = 16 * 1024  # 16 КиБ по docs/api/openapi.yaml

_ERROR_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._~-]{1,64}$")
_ALLOWED_ROLES = frozenset({"student", "group_lead", "teacher", "special_staff", "admin"})
_FORBIDDEN_BODY_FIELDS = frozenset({"user_id", "role", "status"})
_CODES_REQUIRING_ERRORS = frozenset({"VALIDATION_ERROR", "INVALID_NEW_TIME"})

_SAFE_EXTERNAL_SCHEDULE_MESSAGES: dict[str, str] = {
    "EXTERNAL_SCHEDULE_TIMEOUT": "Сервис расписания не ответил вовремя.",
    "EXTERNAL_SCHEDULE_BAD_RESPONSE": "Не удалось проверить расписание.",
    "EXTERNAL_SCHEDULE_UNAVAILABLE": "Сервис расписания недоступен.",
}


def _new_correlation_id(correlation_id: str | None) -> str:
    if isinstance(correlation_id, str):
        cleaned = correlation_id.strip()
        if 1 <= len(cleaned) <= 128:
            return cleaned
    return f"req-{uuid4().hex[:16]}"


def _format_field_name(location: FieldLocation, field: str) -> str:
    """Для body приводит имя поля к JSON Pointer (/field или '' для всего тела)."""
    if location != "body":
        return field
    if not field:
        return ""
    return field if field.startswith("/") else f"/{field}"


def _collect_header_values(
    headers: Iterable[tuple[str, str]] | Mapping[str, str],
    target_name: str,
) -> list[str]:
    target = target_name.lower()
    items = headers.items() if isinstance(headers, Mapping) else headers
    return [value for name, value in items if name.lower() == target]


@dataclass(frozen=True)
class FieldError:
    """Уточнение ошибки конкретного поля или параметра (Error.errors[])."""

    location: FieldLocation
    field: str
    message: str

    def __post_init__(self) -> None:
        if self.location not in ("body", "query", "path", "header"):
            raise ValueError(f"Недопустимое расположение поля: {self.location}")
        if not self.message.strip():
            raise ValueError("Сообщение об ошибке поля не может быть пустым")

    def to_dict(self) -> dict[str, str]:
        return {
            "in": self.location,
            "field": _format_field_name(self.location, self.field),
            "message": self.message,
        }


@dataclass(frozen=True)
class HttpErrorResponse:
    """Готовый к сериализации HTTP-ответ ошибки, строго соответствующий схеме Error из OpenAPI."""

    status_code: int
    code: str
    message: str
    correlation_id: str
    errors: tuple[FieldError, ...] = ()

    def __post_init__(self) -> None:
        if not (400 <= self.status_code <= 599):
            raise ValueError("Ошибка HTTP обязана иметь статус 4xx или 5xx")
        if not _ERROR_CODE_RE.fullmatch(self.code):
            raise ValueError(f"Код ошибки не соответствует формату OpenAPI: {self.code}")
        if not self.message.strip():
            raise ValueError("Поле message не может быть пустым")
        if not (1 <= len(self.correlation_id) <= 128):
            raise ValueError("Поле correlation_id должно иметь длину от 1 до 128 символов")
        if self.code in _CODES_REQUIRING_ERRORS and not self.errors:
            raise ValueError(f"Код {self.code} требует непустой массив errors[] по OpenAPI")

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Cache-Control": "no-store",
            "Content-Type": "application/json; charset=utf-8",
        }

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "correlation_id": self.correlation_id,
        }
        if self.errors:
            body["errors"] = [item.to_dict() for item in self.errors]
        return body

    def to_status_and_body(self) -> tuple[int, dict[str, Any]]:
        return self.status_code, self.to_dict()

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


# --- Базовые исключения HTTP-границы ---


class ApiError(Exception):
    """Базовое исключение HTTP-слоя с фиксированным статусом и безопасным текстом."""

    status_code: int = 500
    code: str = "INTERNAL_ERROR"
    default_message: str = "Не удалось обработать запрос."

    def __init__(
        self,
        message: str | None = None,
        *,
        errors: Iterable[FieldError] = (),
    ) -> None:
        self.public_message = message or self.default_message
        self.errors = tuple(errors)
        super().__init__(self.public_message)


class RequestValidationProblem(ApiError):
    status_code = 400
    code = "VALIDATION_ERROR"
    default_message = "Проверьте параметры запроса."


class GatewayContextError(ApiError):
    status_code = 403
    code = "ACCESS_DENIED"
    default_message = "Операция недоступна для текущей роли."


class JobNotFoundError(ApiError):
    """Одинаковый 404 и при отсутствии брони, и при обращении к чужой брони (Н40 / К8)."""

    status_code = 404
    code = "JOB_NOT_FOUND"
    default_message = "Бронь не найдена."


class ProposalNotFoundError(ApiError):
    status_code = 404
    code = "PROPOSAL_NOT_FOUND"
    default_message = "Предложение для этой заявки не найдено."


class DecisionConflictError(ApiError):
    status_code = 409
    code = "DECISION_CONFLICT"
    default_message = "Решение уже сохранено с другим выбором или комментарием."


class SpaceNotFoundError(ApiError):
    status_code = 404
    code = "SPACE_NOT_FOUND"
    default_message = "Помещение не найдено."


class RouteNotFoundError(ApiError):
    status_code = 404
    code = "NOT_FOUND"
    default_message = "Операция не найдена."


class MethodNotAllowedError(ApiError):
    status_code = 405
    code = "METHOD_NOT_ALLOWED"
    default_message = "HTTP-метод не поддерживается."


class IdempotencyInProgressError(ApiError):
    status_code = 409
    code = "IDEMPOTENCY_REQUEST_IN_PROGRESS"
    default_message = "Запрос с этим ключом ещё выполняется."


class PayloadTooLargeError(ApiError):
    status_code = 413
    code = "PAYLOAD_TOO_LARGE"
    default_message = "Тело запроса превышает 16 КиБ."


class UnsupportedMediaTypeError(ApiError):
    status_code = 415
    code = "UNSUPPORTED_MEDIA_TYPE"
    default_message = "Используйте application/json."


class ExternalScheduleTimeoutError(ApiError):
    status_code = 503
    code = "EXTERNAL_SCHEDULE_TIMEOUT"
    default_message = "Сервис расписания не ответил вовремя."


class ExternalScheduleBadResponseError(ApiError):
    status_code = 503
    code = "EXTERNAL_SCHEDULE_BAD_RESPONSE"
    default_message = "Не удалось проверить расписание."


class ExternalScheduleUnavailableError(ApiError):
    status_code = 503
    code = "EXTERNAL_SCHEDULE_UNAVAILABLE"
    default_message = "Сервис расписания недоступен."


class CheckInUnavailableError(ApiError):
    status_code = 503
    code = "CHECK_IN_UNAVAILABLE"
    default_message = "Подтверждение явки временно недоступно."


# --- Проверка контекста доверенного шлюза и метаданных HTTP-запроса (INF-04) ---


@dataclass(frozen=True)
class GatewayContext:
    """Проверенный контекст пользователя, полученный строго из заголовков шлюза."""

    user_id: str
    role: str


def extract_gateway_context(
    headers: Iterable[tuple[str, str]] | Mapping[str, str],
) -> GatewayContext:
    """Извлекает ровно по одному валидному X-User-Id и X-User-Role.

    Отсутствующие, дублирующиеся или недопустимые значения отклоняются с 403 ACCESS_DENIED.
    """
    user_ids = _collect_header_values(headers, "X-User-Id")
    roles = _collect_header_values(headers, "X-User-Role")
    if len(user_ids) != 1 or len(roles) != 1:
        raise GatewayContextError("Отсутствует или неоднозначен контекст пользователя.")

    user_id = user_ids[0]
    role = roles[0]
    if not isinstance(user_id, str) or not user_id.strip() or len(user_id) > 128:
        raise GatewayContextError("Некорректный контекст пользователя.")
    if role not in _ALLOWED_ROLES:
        raise GatewayContextError("Операция недоступна для текущей роли.")

    return GatewayContext(user_id=user_id, role=role)


def validate_idempotency_key(
    headers: Iterable[tuple[str, str]] | Mapping[str, str],
) -> str:
    """Проверяет обязательный заголовок Idempotency-Key по схеме OpenAPI."""
    values = _collect_header_values(headers, "Idempotency-Key")
    if not values:
        raise RequestValidationProblem(
            "Отсутствует обязательный заголовок.",
            errors=(
                FieldError(
                    "header",
                    "Idempotency-Key",
                    "Передайте ключ идемпотентности.",
                ),
            ),
        )
    if len(values) > 1:
        raise RequestValidationProblem(
            "Проверьте заголовки запроса.",
            errors=(
                FieldError(
                    "header",
                    "Idempotency-Key",
                    "Заголовок передан несколько раз.",
                ),
            ),
        )
    key = values[0]
    if not isinstance(key, str) or not _IDEMPOTENCY_KEY_RE.fullmatch(key):
        raise RequestValidationProblem(
            "Проверьте заголовки запроса.",
            errors=(
                FieldError(
                    "header",
                    "Idempotency-Key",
                    "Ключ должен содержать от 1 до 64 допустимых ASCII-символов.",
                ),
            ),
        )
    return key


def validate_json_request_meta(content_type: str | None, raw_body: bytes) -> None:
    """Проверяет ограничение размера тела (16 КиБ) и Content-Type: application/json до разбора JSON."""
    if len(raw_body) > JSON_BODY_MAX_BYTES:
        raise PayloadTooLargeError()
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise UnsupportedMediaTypeError()


def reject_forbidden_body_fields(payload: Mapping[str, Any]) -> None:
    """Отклоняет попытку подменить user_id, role или status через JSON-тело (INF-04, Н41)."""
    forbidden = sorted(key for key in payload if key in _FORBIDDEN_BODY_FIELDS)
    if not forbidden:
        return
    field_errors = tuple(
        FieldError(
            "body",
            key,
            f"Поле {key} нельзя передавать в теле запроса.",
        )
        for key in forbidden
    )
    raise RequestValidationProblem(
        "Тело запроса содержит недопустимые поля.",
        errors=field_errors,
    )


def invalid_field(
    field: str,
    location: FieldLocation = "body",
    message: str = "Недопустимое значение поля.",
) -> RequestValidationProblem:
    """Создаёт 400 VALIDATION_ERROR с указанием одного проблемного поля."""
    return RequestValidationProblem(
        message,
        errors=(FieldError(location, field, message),),
    )


# --- Единый маппинг отказов Tool и исключений ядра в HttpErrorResponse ---


def map_tool_result_to_error(
    result: ToolResult,
    *,
    correlation_id: str | None = None,
) -> HttpErrorResponse:
    """Преобразует отказ Tool (passed=False) в стандартизированный ответ Error."""
    if result.passed:
        raise ValueError("Нельзя преобразовать успешный ToolResult в ошибку")

    cid = _new_correlation_id(correlation_id)
    code = result.error_code or "INTERNAL_ERROR"

    if code == "ACCESS_DENIED":
        return HttpErrorResponse(
            status_code=403,
            code="ACCESS_DENIED",
            message="Операция недоступна для текущей роли.",
            correlation_id=cid,
        )
    if code == "SPACE_UNAVAILABLE":
        return HttpErrorResponse(
            status_code=409,
            code="SPACE_UNAVAILABLE",
            message="Помещение занято в выбранный интервал.",
            correlation_id=cid,
        )
    if code == "SPACE_UNAVAILABLE_DUE_TO_MAINTENANCE":
        return HttpErrorResponse(
            status_code=409,
            code="SPACE_UNAVAILABLE_DUE_TO_MAINTENANCE",
            message="Помещение закрыто на ремонт.",
            correlation_id=cid,
        )
    if code == "BOOKING_LIMIT_EXCEEDED":
        return HttpErrorResponse(
            status_code=422,
            code="BOOKING_LIMIT_EXCEEDED",
            message="Превышен лимит бронирования.",
            correlation_id=cid,
        )
    if code == "INVALID_NEW_TIME":
        raw_field = result.details.get("field")
        field = raw_field if isinstance(raw_field, str) and raw_field.strip() else "start_time"
        return HttpErrorResponse(
            status_code=422,
            code="INVALID_NEW_TIME",
            message="Новое время недопустимо.",
            correlation_id=cid,
            errors=(
                FieldError(
                    "body",
                    field,
                    "Указанное время нарушает правила бронирования.",
                ),
            ),
        )
    if code in _SAFE_EXTERNAL_SCHEDULE_MESSAGES:
        return HttpErrorResponse(
            status_code=503,
            code=code,
            message=_SAFE_EXTERNAL_SCHEDULE_MESSAGES[code],
            correlation_id=cid,
        )

    return HttpErrorResponse(
        status_code=500,
        code="INTERNAL_ERROR",
        message="Не удалось обработать запрос.",
        correlation_id=cid,
    )


def map_exception_to_error(
    exc: BaseException,
    *,
    correlation_id: str | None = None,
    default_in: FieldLocation = "body",
) -> HttpErrorResponse:
    """Преобразует любое доменное, HTTP- или неожиданное исключение в безопасный Error.

    Гарантирует отсутствие трасс Python, путей к файлам, SQL и текстов внутренних исключений.
    """
    cid = _new_correlation_id(correlation_id)

    if isinstance(exc, ApiError):
        errors = exc.errors
        if exc.code in _CODES_REQUIRING_ERRORS and not errors:
            errors = (FieldError(default_in, "", exc.public_message),)
        return HttpErrorResponse(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.public_message,
            correlation_id=cid,
            errors=errors,
        )

    if isinstance(exc, JobNotCompletedError):
        return HttpErrorResponse(409, exc.code, "Проверки заявки ещё не завершены.", cid)

    if isinstance(exc, AdvisorTimeoutError):
        return HttpErrorResponse(504, exc.code, "Агент не ответил вовремя.", cid)

    if isinstance(exc, InvalidAdvisorResponse):
        return HttpErrorResponse(502, exc.code, "Ответ агента не прошёл проверку.", cid)

    if isinstance(exc, ValidationError):
        field = exc.field if isinstance(exc.field, str) else ""
        if field == "end_time":
            field_msg = "Окончание должно быть позже начала."
        else:
            field_msg = "Некорректное значение параметра."
        return HttpErrorResponse(
            status_code=400,
            code="VALIDATION_ERROR",
            message="Проверьте параметры запроса.",
            correlation_id=cid,
            errors=(FieldError(default_in, field, field_msg),),
        )

    if isinstance(exc, UnknownOperation):
        return HttpErrorResponse(
            status_code=400,
            code="UNKNOWN_OPERATION",
            message="Запрошенная операция не поддерживается.",
            correlation_id=cid,
        )

    if isinstance(exc, AccessDenied):
        return HttpErrorResponse(
            status_code=403,
            code="ACCESS_DENIED",
            message="Операция недоступна для текущей роли.",
            correlation_id=cid,
        )

    if isinstance(exc, InvalidStateTransition):
        return HttpErrorResponse(
            status_code=409,
            code="INVALID_STATE_TRANSITION",
            message="Состояние брони не допускает операцию.",
            correlation_id=cid,
        )

    if isinstance(exc, CheckInWindowClosed):
        return HttpErrorResponse(
            status_code=409,
            code="CHECK_IN_WINDOW_CLOSED",
            message="Сейчас подтвердить явку нельзя.",
            correlation_id=cid,
        )

    if isinstance(exc, PayloadMismatch):
        return HttpErrorResponse(
            status_code=409,
            code="IDEMPOTENCY_KEY_PAYLOAD_MISMATCH",
            message="Этот ключ использован для другого запроса.",
            correlation_id=cid,
        )

    if isinstance(exc, DispatchInProgress):
        return HttpErrorResponse(
            status_code=409,
            code="IDEMPOTENCY_REQUEST_IN_PROGRESS",
            message="Запрос с этим ключом ещё выполняется.",
            correlation_id=cid,
        )

    if isinstance(exc, SlotConflict):
        return map_tool_result_to_error(exc.result, correlation_id=cid)

    exc_code = getattr(exc, "code", None)
    if isinstance(exc_code, str) and exc_code in _SAFE_EXTERNAL_SCHEDULE_MESSAGES:
        return HttpErrorResponse(
            status_code=503,
            code=exc_code,
            message=_SAFE_EXTERNAL_SCHEDULE_MESSAGES[exc_code],
            correlation_id=cid,
        )

    # Любой непредвиденный сбой (БД, I/O, баг кода) скрывается за безопасным 500 INTERNAL_ERROR
    return HttpErrorResponse(
        status_code=500,
        code="INTERNAL_ERROR",
        message="Не удалось обработать запрос.",
        correlation_id=cid,
    )


def write_http_error(
    handler: Any,
    exc: BaseException,
    *,
    correlation_id: str | None = None,
    default_in: FieldLocation = "body",
) -> HttpErrorResponse:
    """Преобразует исключение в Error и отправляет ответ через BaseHTTPRequestHandler."""
    err = map_exception_to_error(
        exc,
        correlation_id=correlation_id,
        default_in=default_in,
    )
    if err.status_code >= 500 and hasattr(handler, "log_error"):
        handler.log_error("request failed: %s", err.correlation_id)
    payload = json.dumps(err.to_dict(), ensure_ascii=True, sort_keys=True).encode("utf-8")
    handler.send_response(err.status_code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)
    return err
