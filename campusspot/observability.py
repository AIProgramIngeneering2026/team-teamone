"""Структурированное JSON-логирование, correlation ID и защита от утечки секретов."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import re
import sys
from typing import Any
from uuid import uuid4


LOGGER_NAME = "campusspot"
_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_CORRELATION_ID_RE = re.compile(r"^[A-Za-z0-9._~-]{1,64}$")

_SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "apikey",
    "cookie",
    "privatekey",
    "credential",
    "document",
    "rawbody",
    "payload",
    "body",
    "dsn",
)

_BEARER_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_URL_CREDS_RE = re.compile(r"://([^/\s:@]+):([^/\s@]+)@")
_KV_SECRET_RE = re.compile(
    r"\b(password|passwd|secret|token|api[_-]?key|authorization)\s*([:=])\s*[^\s,;\"'&]+",
    re.IGNORECASE,
)

_correlation_id_var: ContextVar[str | None] = ContextVar("campusspot_correlation_id", default=None)
_job_id_var: ContextVar[str | None] = ContextVar("campusspot_job_id", default=None)


def _extract_single_header(
    headers: Iterable[tuple[str, str]] | Mapping[str, str],
    target_name: str,
) -> str | None:
    target = target_name.lower()
    items = headers.items() if isinstance(headers, Mapping) else headers
    values = [value for name, value in items if name.lower() == target]
    return values[0] if len(values) == 1 else None


def resolve_correlation_id(
    headers: Iterable[tuple[str, str]] | Mapping[str, str] | None = None,
) -> str:
    """Извлекает валидный correlation ID из заголовка или генерирует новый req-..."""
    if headers is not None:
        materialized: Mapping[str, str] | list[tuple[str, str]] = (
            headers if isinstance(headers, Mapping) else list(headers)
        )
        for header_name in ("X-Correlation-ID", "X-Request-ID"):
            candidate = _extract_single_header(materialized, header_name)
            if isinstance(candidate, str):
                cleaned = candidate.strip()
                if _CORRELATION_ID_RE.fullmatch(cleaned):
                    return cleaned
    return f"req-{uuid4().hex[:16]}"


def get_correlation_id() -> str | None:
    return _correlation_id_var.get()


def get_job_id() -> str | None:
    return _job_id_var.get()


def set_job_id(job_id: str | None) -> None:
    _job_id_var.set(job_id)


@contextmanager
def request_context(correlation_id: str) -> Iterator[str]:
    """Привязывает correlation_id к текущему запросу и изолирует job_id."""
    cid_token = _correlation_id_var.set(correlation_id)
    job_token = _job_id_var.set(None)
    try:
        yield correlation_id
    finally:
        _job_id_var.reset(job_token)
        _correlation_id_var.reset(cid_token)


@contextmanager
def job_context(job_id: str) -> Iterator[str]:
    """Привязывает job_id к контексту выполнения Job и её дочерних вызовов."""
    job_token = _job_id_var.set(job_id)
    try:
        yield job_id
    finally:
        _job_id_var.reset(job_token)


def _redact_text(text: str) -> str:
    redacted = _BEARER_RE.sub(r"\1 [REDACTED]", text)
    redacted = _URL_CREDS_RE.sub("://[REDACTED]@", redacted)
    return _KV_SECRET_RE.sub(r"\1\2[REDACTED]", redacted)


def _is_sensitive_key(key_name: str | None) -> bool:
    if not key_name:
        return False
    normalized = re.sub(r"[\s_-]+", "", key_name.lower())
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


def sanitize_log_data(value: Any, *, key_name: str | None = None) -> Any:
    """Удаляет или маскирует секреты и пользовательские данные перед записью в журнал."""
    if _is_sensitive_key(key_name):
        return "[REDACTED]"
    if isinstance(value, Mapping):
        return {
            str(key): sanitize_log_data(item, key_name=str(key))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_log_data(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _redact_text(str(value))


class StructuredJsonFormatter(logging.Formatter):
    """Форматирует записи журнала CampusSpot в одну валидную JSON-строку."""

    def format(self, record: logging.LogRecord) -> str:
        structured = getattr(record, "structured_event", None)
        if isinstance(structured, Mapping):
            payload = sanitize_log_data(structured)
        else:
            payload = {
                "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "level": record.levelname,
                "event": "log",
                "component": record.name,
                "message": _redact_text(record.getMessage()),
                "correlation_id": get_correlation_id(),
                "job_id": get_job_id(),
            }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def configure_logging(level: str = "INFO", *, stream: Any = None) -> logging.Logger:
    """Настраивает JSON-логгер приложения и проверяет допустимость уровня логирования."""
    normalized = level.strip().upper() if isinstance(level, str) else ""
    if normalized not in _VALID_LOG_LEVELS:
        raise ValueError(f"Недопустимый уровень логирования: {level}")

    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(getattr(logging, normalized))

    for existing in logger.handlers:
        if getattr(existing, "_campusspot_json", False):
            if stream is not None and isinstance(existing, logging.StreamHandler):
                existing.setStream(stream)
            return logger

    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(StructuredJsonFormatter())
    handler._campusspot_json = True  # type: ignore[attr-defined]
    logger.addHandler(handler)
    return logger


# Валидатор может включать в причину имена произвольных полей ответа Tool.
# В журнал передаём только известную категорию, без исходного текста.
_VALIDATION_REASONS = {
    "недопустимые поля ответа агента": "unexpected_fields",
    "отсутствуют обязательные поля ответа агента": "missing_fields",
    "уверенность агента вне диапазона [0, 1]": "confidence_out_of_range",
    "уверенность агента должна быть числом": "invalid_confidence",
    "действие агента вне закрытого перечня": "invalid_action",
    "значение evidence не совпадает со входными данными агента": "evidence_mismatch",
    "evidence ссылается на поле вне переданного контекста": "unknown_evidence_field",
}


def _audit_fields(event: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Не сохраняем контекст Job, текст совета, документы и комментарии."""
    if event in {"job_proposal", "proposal_decision"}:
        return {"proposal_id": fields.get("proposal_id")}
    if event == "advisor_analysis_failed":
        if "validation_reason" not in fields:
            return {}
        reason = fields["validation_reason"]
        category = reason.partition(":")[0] if isinstance(reason, str) else ""
        return {"validation_reason": _VALIDATION_REASONS.get(category, "invalid_response")}
    return fields


def emit_event(
    event: str,
    *,
    level: int = logging.INFO,
    component: str,
    operation: str,
    job_id: str | None = None,
    correlation_id: str | None = None,
    outcome: str | None = None,
    error_code: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Пишет структурированное событие с контекстом запроса и Job в журнал."""
    resolved_cid = correlation_id if correlation_id is not None else get_correlation_id()
    resolved_job_id = job_id if job_id is not None else get_job_id()

    raw_payload: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "level": logging.getLevelName(level),
        "event": event,
        "component": component,
        "operation": operation,
        "correlation_id": resolved_cid,
        "job_id": resolved_job_id,
    }
    if outcome is not None:
        raw_payload["outcome"] = outcome
    if error_code is not None:
        raw_payload["error_code"] = error_code
    for key, value in _audit_fields(event, fields).items():
        if value is not None:
            raw_payload[key] = value

    sanitized = sanitize_log_data(raw_payload)
    logging.getLogger(LOGGER_NAME).log(level, event, extra={"structured_event": sanitized})
    return sanitized
