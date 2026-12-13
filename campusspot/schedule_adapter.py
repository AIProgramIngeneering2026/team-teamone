"""HTTP-адаптер внешнего сервиса учебного расписания для проверки конфликтов (UC-05)."""

from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from datetime import datetime
import http.client
import json
from math import isfinite
import socket
from threading import BoundedSemaphore, Thread, TIMEOUT_MAX
from time import monotonic
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from .api.errors import (
    ExternalScheduleBadResponseError,
    ExternalScheduleTimeoutError,
    ExternalScheduleUnavailableError,
)
from .conflict_check import ScheduleSlot


DEFAULT_SCHEDULE_TIMEOUT_SECONDS = 2.0
DEFAULT_SCHEDULE_TOTAL_TIMEOUT_SECONDS = 3.0
_MAX_IN_FLIGHT_REQUESTS = 16


class _TemporaryScheduleError(ExternalScheduleUnavailableError):
    """Сервис временно недоступен и не задал Retry-After."""


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Временная метка должна быть строкой")
    parsed = datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("Временная метка должна содержать смещение часового пояса")
    return parsed


class HttpScheduleAdapter:
    """Запрашивает занятые учебные слоты аудитории у внешнего сервиса по HTTP.

    Реализует контракт ScheduleSource; базовый URL подменяется для тестов.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = DEFAULT_SCHEDULE_TIMEOUT_SECONDS,
        total_timeout_seconds: float = DEFAULT_SCHEDULE_TOTAL_TIMEOUT_SECONDS,
    ) -> None:
        parsed = urlsplit(base_url.strip()) if isinstance(base_url, str) else None
        if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Передайте корректный HTTP(S) базовый URL сервиса расписания")
        if not all(
            isfinite(value) and 0 < value <= TIMEOUT_MAX
            for value in (timeout_seconds, total_timeout_seconds)
        ):
            raise ValueError("Таймауты должны быть положительными конечными числами")
        self._base_url = base_url.strip().rstrip("/")
        self._timeout_seconds = float(timeout_seconds)
        self._total_timeout_seconds = float(total_timeout_seconds)
        self._in_flight = BoundedSemaphore(_MAX_IN_FLIGHT_REQUESTS)

    @property
    def base_url(self) -> str:
        return self._base_url

    def build_url(self, space_id: str) -> str:
        encoded = quote(space_id, safe="")
        return f"{self._base_url}/v1/spaces/{encoded}/schedule"

    def get_slots_for_space(self, space_id: str) -> list[ScheduleSlot]:
        """Возвращает учебные занятия аудитории из внешнего сервиса расписания."""
        operation_deadline = monotonic() + self._total_timeout_seconds
        try:
            return self._get_slots_once(space_id, operation_deadline)
        except _TemporaryScheduleError:
            # Повторяем только GET и только один раз. Срок остаётся общим.
            return self._get_slots_once(space_id, operation_deadline)

    def _get_slots_once(self, space_id: str, operation_deadline: float) -> list[ScheduleSlot]:
        remaining = operation_deadline - monotonic()
        if remaining <= 0 or not self._in_flight.acquire(timeout=remaining):
            raise ExternalScheduleTimeoutError()

        attempt_deadline = min(operation_deadline, monotonic() + self._timeout_seconds)
        result: Future[list[ScheduleSlot]] = Future()

        def fetch() -> None:
            try:
                remaining = attempt_deadline - monotonic()
                if remaining <= 0:
                    raise ExternalScheduleTimeoutError()
                result.set_result(self._fetch_slots(space_id, remaining))
            except Exception as exc:
                result.set_exception(exc)
            finally:
                self._in_flight.release()

        # The socket timeout limits an individual wait for data. A separate wait
        # enforces the deadline even if HTTP headers and body arrive in stages.
        # Keep the semaphore slot until the network call has actually finished.
        try:
            Thread(target=fetch, name="schedule-http", daemon=True).start()
        except RuntimeError as exc:
            self._in_flight.release()
            raise ExternalScheduleUnavailableError() from exc

        try:
            return result.result(timeout=max(0.0, attempt_deadline - monotonic()))
        except FutureTimeoutError as exc:
            raise ExternalScheduleTimeoutError() from exc

    def _fetch_slots(self, space_id: str, socket_timeout: float) -> list[ScheduleSlot]:
        request = Request(
            self.build_url(space_id),
            method="GET",
            headers={"Accept": "application/json"},
        )
        try:
            try:
                response = urlopen(request, timeout=socket_timeout)
            except HTTPError as exc:
                # У HTTPError тоже есть тело. Читаем и закрываем ответ до повтора.
                response = exc
            with response:
                status = response.status
                headers = response.headers
                raw_body = response.read()
        except (TimeoutError, socket.timeout) as exc:
            raise ExternalScheduleTimeoutError() from exc
        except URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise ExternalScheduleTimeoutError() from exc
            raise ExternalScheduleUnavailableError() from exc
        except (http.client.HTTPException, OSError) as exc:
            raise ExternalScheduleUnavailableError() from exc

        if status in {502, 503, 504} and "Retry-After" not in headers:
            raise _TemporaryScheduleError()
        if status != 200:
            if 500 <= status < 600:
                raise ExternalScheduleUnavailableError()
            raise ExternalScheduleBadResponseError()

        content_type = (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise ExternalScheduleBadResponseError()
        if (headers.get("X-Schedule-Contract") or "").strip() != "v1":
            raise ExternalScheduleBadResponseError()

        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if not isinstance(payload, dict) or payload.get("space_id") != space_id:
                raise ValueError("space_id в ответе не совпадает с запрошенным помещением")
            raw_slots = payload["slots"]
            if not isinstance(raw_slots, list):
                raise ValueError("Поле slots должно быть массивом")
            return [
                ScheduleSlot(
                    space_id=space_id,
                    start_time=_parse_timestamp(item["start_time"]),
                    end_time=_parse_timestamp(item["end_time"]),
                    title=str(item.get("title", "Учебное занятие")),
                )
                for item in raw_slots
            ]
        except (UnicodeDecodeError, ValueError, TypeError, KeyError) as exc:
            raise ExternalScheduleBadResponseError() from exc
