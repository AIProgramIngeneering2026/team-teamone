"""Mock-агент, безопасный контекст и проверка ответа (Практика 8, пункт 8.3).

Сценарий «агент предлагает, оператор решает» подключается к завершённой
заявке (Job) через существующий контракт ``Tool`` под именем
``"booking_advisor"``. Модуль отвечает только за подготовку входа агента,
вызов mock-инструмента и строгую проверку его ответа до сохранения.
Хранение предложения и решения оператора относятся к пункту 8.4 и здесь
не реализуются: валидатор возвращает нормализованный ``AgentAdvice``,
который вызывающий код сохраняет отдельным шагом.
"""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import Future, TimeoutError as FuturesTimeoutError
from contextvars import copy_context
from dataclasses import dataclass
from datetime import timezone
import logging
from math import isfinite
from threading import BoundedSemaphore, Thread, TIMEOUT_MAX
from time import monotonic
from typing import Any

from .job import Job
from .observability import emit_event
from .tool_contract import Tool, ToolParams, ToolResult


ADVISOR_TOOL_NAME = "booking_advisor"
ADVISOR_CONTEXT_KEY = "advisor_context"
REDACTED_USER_ID = "redacted"

ADVISOR_TIMEOUT_SECONDS = 2.0
MAX_REASON_LENGTH = 500
_MAX_IN_FLIGHT_ADVISOR_CALLS = 16
_DEFAULT_IN_FLIGHT = BoundedSemaphore(_MAX_IN_FLIGHT_ADVISOR_CALLS)

COMPLETED_JOB_STATUSES = frozenset({"CONFIRMED", "CANCELLED", "USED", "EXPIRED"})

# Закрытый перечень допустимых рекомендаций (docs/proposal-contract.md).
PROPOSAL_ACTIONS = frozenset(
    {
        "offer_alternative_space",
        "verify_external_schedule",
        "explain_access_policy",
        "no_action_needed",
        "manual_review",
    }
)

# Единственные поля, которые код вправе передать агенту. Всё остальное
# (user_id, заголовки, ключи идемпотентности, extra) агенту недоступно.
ADVISOR_CONTEXT_FIELDS = (
    "job_id",
    "job_status",
    "space_id",
    "space_category",
    "role",
    "start_time",
    "end_time",
    "failed_tool",
    "error_code",
    "checks_passed",
    "checks_total",
)

_ADVICE_KEYS = frozenset({"action", "reason", "evidence", "confidence"})
_EVIDENCE_KEYS = frozenset({"field", "value"})

# Коды отказов проверок, для которых у mock-агента есть предметный совет.
_ALTERNATIVE_SPACE_CODES = frozenset(
    {"SPACE_UNAVAILABLE", "SPACE_UNAVAILABLE_DUE_TO_MAINTENANCE"}
)
_SCHEDULE_CODES = frozenset(
    {
        "EXTERNAL_SCHEDULE_TIMEOUT",
        "EXTERNAL_SCHEDULE_UNAVAILABLE",
        "EXTERNAL_SCHEDULE_BAD_RESPONSE",
    }
)
_POLICY_CODES = frozenset(
    {"ACCESS_DENIED", "BOOKING_LIMIT_EXCEEDED", "INVALID_NEW_TIME"}
)


class JobNotCompletedError(ValueError):
    """Анализ запрошен для заявки, которая ещё выполняется."""

    code = "JOB_NOT_COMPLETED"


class AdvisorTimeoutError(Exception):
    """Mock-агент не ответил в пределах отведённого времени."""

    code = "ADVISOR_TIMEOUT"


class InvalidAdvisorResponse(ValueError):
    """Ответ агента нарушает закрытую схему или не совпадает с контекстом."""

    code = "ADVISOR_INVALID_RESPONSE"

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class AgentAdvice:
    """Нормализованный и проверенный совет агента (без решения оператора)."""

    action: str
    reason: str
    evidence: tuple[Mapping[str, Any], ...]
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "reason": self.reason,
            "evidence": [dict(item) for item in self.evidence],
            "confidence": self.confidence,
        }


def _validate_timeout(timeout_seconds: float) -> float:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not isfinite(timeout_seconds)
        or not (0 < timeout_seconds <= TIMEOUT_MAX)
    ):
        raise ValueError("таймаут агента должен быть положительным конечным числом")
    return float(timeout_seconds)


def build_advisor_context(job: Job) -> dict[str, Any]:
    """Собрать для агента словарь строго из разрешённых полей Job.

    Идентификатор заявителя, ``extra`` и история проверок сверх кодов
    отказа в контекст не попадают: агент видит только 11 полей контракта.
    ``failed_tool`` и ``error_code`` берутся из последней неуспешной
    проверки истории, а при успешном завершении остаются ``None``.
    """
    failed_tool: str | None = None
    error_code: str | None = None
    for check in job.history:
        if not check.passed:
            failed_tool = check.tool_name
            error_code = check.error_code

    return {
        "job_id": job.job_id,
        "job_status": job.status,
        "space_id": job.params.space_id,
        "space_category": job.params.space_category,
        "role": job.params.role,
        "start_time": job.params.start_time.astimezone(timezone.utc).isoformat(),
        "end_time": job.params.end_time.astimezone(timezone.utc).isoformat(),
        "failed_tool": failed_tool,
        "error_code": error_code,
        "checks_passed": sum(1 for check in job.history if check.passed),
        "checks_total": len(job.history),
    }


def build_advisor_params(job: Job) -> ToolParams:
    """Сформировать вход Tool: нейтральный user_id и контекст в extra."""
    return ToolParams(
        job_id=job.job_id,
        user_id=REDACTED_USER_ID,
        role=job.params.role,
        space_id=job.params.space_id,
        space_category=job.params.space_category,
        start_time=job.params.start_time,
        end_time=job.params.end_time,
        extra={ADVISOR_CONTEXT_KEY: build_advisor_context(job)},
    )


def _values_match(expected: Any, actual: Any) -> bool:
    """Сравнить факт из evidence со входом с точным совпадением типа (bool и float не равны int)."""
    return type(expected) is type(actual) and expected == actual


def validate_agent_advice(
    details: Any,
    context: Mapping[str, Any],
) -> AgentAdvice:
    """Проверить ответ агента по закрытой схеме до сохранения.

    Отклоняются лишние поля (включая попытки записать решение оператора
    или статус Job), неизвестное действие, пустое обоснование, уверенность
    вне [0, 1], пустой evidence и любой факт, не совпадающий со входом.
    """
    if not isinstance(details, Mapping):
        raise InvalidAdvisorResponse("ответ агента не является объектом")

    keys = set(details.keys())
    extra_keys = keys - _ADVICE_KEYS
    if extra_keys:
        raise InvalidAdvisorResponse(
            "недопустимые поля ответа агента: " + ", ".join(sorted(map(str, extra_keys)))
        )
    missing = _ADVICE_KEYS - keys
    if missing:
        raise InvalidAdvisorResponse(
            "отсутствуют обязательные поля ответа агента: "
            + ", ".join(sorted(map(str, missing)))
        )

    action = details["action"]
    if not isinstance(action, str) or action not in PROPOSAL_ACTIONS:
        raise InvalidAdvisorResponse("действие агента вне закрытого перечня")

    reason = details["reason"]
    if not isinstance(reason, str) or not reason.strip():
        raise InvalidAdvisorResponse("обоснование агента пустое")
    if len(reason) > MAX_REASON_LENGTH:
        raise InvalidAdvisorResponse("обоснование агента превышает допустимую длину")

    confidence = details["confidence"]
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not isfinite(confidence)
    ):
        raise InvalidAdvisorResponse("уверенность агента должна быть числом")
    if not 0 <= confidence <= 1:
        raise InvalidAdvisorResponse("уверенность агента вне диапазона [0, 1]")

    evidence = details["evidence"]
    if not isinstance(evidence, (list, tuple)) or not evidence:
        raise InvalidAdvisorResponse("evidence агента должно быть непустым массивом")

    checked: list[Mapping[str, Any]] = []
    for item in evidence:
        if not isinstance(item, Mapping) or set(item.keys()) != _EVIDENCE_KEYS:
            raise InvalidAdvisorResponse(
                "элемент evidence должен содержать только поля field и value"
            )
        field = item["field"]
        if not isinstance(field, str) or field not in context:
            raise InvalidAdvisorResponse("evidence ссылается на поле вне переданного контекста")
        if not _values_match(context[field], item["value"]):
            raise InvalidAdvisorResponse(
                "значение evidence не совпадает со входными данными агента"
            )
        checked.append({"field": field, "value": item["value"]})

    return AgentAdvice(
        action=action,
        reason=reason,
        evidence=tuple(checked),
        confidence=float(confidence),
    )


class MockBookingAdvisorTool:
    """Детерминированный mock-агент без LLM, сети и ключей.

    Читает только ``params.extra["advisor_context"]`` и возвращает готовый
    совет по коду отказа завершённой заявки. Никаких записей и внешних
    вызовов не выполняет: решение всегда остаётся за оператором.
    """

    name = ADVISOR_TOOL_NAME

    def execute(self, params: ToolParams) -> ToolResult:
        context = params.extra.get(ADVISOR_CONTEXT_KEY)
        if not isinstance(context, Mapping):
            return ToolResult(
                passed=False,
                tool_name=self.name,
                error_code="ADVISOR_INVALID_RESPONSE",
                message="Агент не получил контекст завершённой заявки",
            )

        error_code = context.get("error_code")
        job_status = context.get("job_status")
        if error_code in _ALTERNATIVE_SPACE_CODES:
            advice: dict[str, Any] = {
                "action": "offer_alternative_space",
                "reason": (
                    "Помещение занято или закрыто на выбранный интервал. "
                    "Дежурный может предложить другую аудиторию той же категории."
                ),
                "evidence": [
                    {"field": "error_code", "value": error_code},
                    {"field": "space_id", "value": context.get("space_id")},
                    {"field": "space_category", "value": context.get("space_category")},
                ],
                "confidence": 0.85,
            }
        elif error_code in _SCHEDULE_CODES:
            advice = {
                "action": "verify_external_schedule",
                "reason": (
                    "Внешний сервис расписания не дал проверяемого ответа. "
                    "Перед ручным повтором стоит сверить его доступность."
                ),
                "evidence": [
                    {"field": "error_code", "value": error_code},
                    {"field": "failed_tool", "value": context.get("failed_tool")},
                ],
                "confidence": 0.8,
            }
        elif error_code in _POLICY_CODES:
            advice = {
                "action": "explain_access_policy",
                "reason": (
                    "Отказ связан с правилами бронирования: ролью, лимитом "
                    "или недопустимым временем. Пользователю нужно разъяснить правило."
                ),
                "evidence": [
                    {"field": "error_code", "value": error_code},
                    {"field": "role", "value": context.get("role")},
                ],
                "confidence": 0.8,
            }
        elif job_status in {"CONFIRMED", "USED"} and error_code is None:
            advice = {
                "action": "no_action_needed",
                "reason": (
                    "Заявка завершена штатно после прохождения обязательных "
                    "проверок. Вмешательство дежурного не требуется."
                ),
                "evidence": [
                    {"field": "job_status", "value": job_status},
                    {"field": "checks_passed", "value": context.get("checks_passed")},
                ],
                "confidence": 0.95,
            }
        else:
            evidence = [{"field": "job_status", "value": job_status}]
            if error_code is not None:
                evidence.append({"field": "error_code", "value": error_code})
            advice = {
                "action": "manual_review",
                "reason": (
                    "Для завершённой заявки нет автоматического сценария. "
                    "Случай стоит передать на ручной разбор дежурному."
                ),
                "evidence": evidence,
                "confidence": 0.6,
            }

        return ToolResult(passed=True, tool_name=self.name, details=advice)


def call_advisor_tool(
    tool: Tool,
    params: ToolParams,
    *,
    timeout_seconds: float = ADVISOR_TIMEOUT_SECONDS,
    semaphore: BoundedSemaphore | None = None,
) -> ToolResult:
    """Вызвать агента в daemon-потоке с неблокирующим таймаутом и лимитом параллельности.

    Таймаут или исключение инструмента превращаются в ``AdvisorTimeoutError``
    и ``InvalidAdvisorResponse`` соответственно, чтобы вызывающий код мог
    вернуть предусмотренную ошибку, ничего не сохраняя.
    """
    timeout = _validate_timeout(timeout_seconds)
    sem = semaphore if semaphore is not None else _DEFAULT_IN_FLIGHT
    deadline = monotonic() + timeout
    if not sem.acquire(timeout=timeout):
        raise AdvisorTimeoutError("агент не ответил вовремя")

    future: Future[ToolResult] = Future()
    ctx = copy_context()

    def run_tool() -> None:
        try:
            future.set_result(tool.execute(params))
        except Exception as exc:
            future.set_exception(exc)
        finally:
            sem.release()

    try:
        Thread(target=ctx.run, args=(run_tool,), name="booking-advisor", daemon=True).start()
    except RuntimeError as exc:
        sem.release()
        raise InvalidAdvisorResponse("не удалось запустить инструмент агента") from exc

    try:
        result = future.result(timeout=max(0.0, deadline - monotonic()))
    except FuturesTimeoutError:
        raise AdvisorTimeoutError("агент не ответил вовремя") from None
    except Exception as exc:  # инструмент упал — ответ не может считаться валидным
        raise InvalidAdvisorResponse("инструмент агента завершился ошибкой") from exc

    if not isinstance(result, ToolResult) or result.tool_name != ADVISOR_TOOL_NAME:
        raise InvalidAdvisorResponse("инструмент вернул результат другого агента")
    if not result.passed:
        raise InvalidAdvisorResponse("агент сообщил о невозможности дать совет")
    return result


class BookingAdvisorService:
    """Анализ завершённой Job: проверка статуса → контекст → Tool → проверка → AgentAdvice."""

    def __init__(self, tool: Tool, *, timeout_seconds: float = ADVISOR_TIMEOUT_SECONDS) -> None:
        self._tool = tool
        self._timeout_seconds = _validate_timeout(timeout_seconds)
        self._in_flight = BoundedSemaphore(_MAX_IN_FLIGHT_ADVISOR_CALLS)

    def analyze(self, job: Job) -> AgentAdvice:
        if job.status not in COMPLETED_JOB_STATUSES:
            raise JobNotCompletedError("анализ доступен только для завершённой заявки")

        params = build_advisor_params(job)
        context = params.extra[ADVISOR_CONTEXT_KEY]
        try:
            result = call_advisor_tool(
                self._tool,
                params,
                timeout_seconds=self._timeout_seconds,
                semaphore=self._in_flight,
            )
            return validate_agent_advice(result.details, context)
        except AdvisorTimeoutError:
            emit_event(
                "advisor_analysis_failed",
                level=logging.WARNING,
                component="advisor",
                operation="analyze_job",
                job_id=job.job_id,
                outcome="timeout",
                error_code=AdvisorTimeoutError.code,
            )
            raise
        except InvalidAdvisorResponse as exc:
            emit_event(
                "advisor_analysis_failed",
                level=logging.WARNING,
                component="advisor",
                operation="analyze_job",
                job_id=job.job_id,
                outcome="invalid_response",
                error_code=InvalidAdvisorResponse.code,
                validation_reason=exc.reason,
            )
            raise
