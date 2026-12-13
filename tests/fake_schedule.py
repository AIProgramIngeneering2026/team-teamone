"""Управляемый локальный fake-сервис учебного расписания для интеграционных тестов."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import threading
from typing import Any
from urllib.parse import unquote, urlsplit


_SCHEDULE_PATH = re.compile(r"^/v1/spaces/([^/]+)/schedule$")


@dataclass(frozen=True)
class RecordedRequest:
    """Снимок входящего HTTP-запроса, полученного fake-сервером."""

    method: str
    path: str
    query: str
    headers: dict[str, str]


@dataclass(frozen=True)
class FakeResponse:
    """Описание управляемого HTTP-ответа fake-сервера."""

    status: int = 200
    body: bytes | str | dict[str, Any] | list[Any] | None = None
    headers: dict[str, str] | None = None
    delay_seconds: float = 0.0
    drop_connection: bool = False
    body_delay_seconds: float = 0.0

    @classmethod
    def json_ok(
        cls,
        space_id: str,
        slots: list[dict[str, Any]],
        *,
        headers: dict[str, str] | None = None,
        delay_seconds: float = 0.0,
    ) -> FakeResponse:
        return cls(
            status=200,
            body={"space_id": space_id, "slots": slots},
            headers=headers,
            delay_seconds=delay_seconds,
        )

    @classmethod
    def error(
        cls,
        status: int,
        *,
        code: str = "SCHEDULE_ERROR",
        message: str = "Schedule service error",
        headers: dict[str, str] | None = None,
        delay_seconds: float = 0.0,
    ) -> FakeResponse:
        return cls(
            status=status,
            body={"code": code, "message": message},
            headers=headers,
            delay_seconds=delay_seconds,
        )


class FakeScheduleServer:
    """Локальный HTTP fake-сервер учебного расписания на свободном порту."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._schedules: dict[str, list[dict[str, Any]]] = {}
        self._queue: deque[FakeResponse] = deque()
        self._default_response: FakeResponse | None = None
        self._requests: list[RecordedRequest] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int | None = None

    @property
    def base_url(self) -> str:
        if self._port is None:
            raise RuntimeError("FakeScheduleServer ещё не запущен")
        return f"http://127.0.0.1:{self._port}"

    @property
    def requests(self) -> list[RecordedRequest]:
        with self._lock:
            return list(self._requests)

    def set_schedule(self, space_id: str, slots: list[dict[str, Any]]) -> None:
        """Задать список учебных занятий для указанной аудитории."""
        with self._lock:
            self._schedules[space_id] = [dict(slot) for slot in slots]

    def enqueue(self, *responses: FakeResponse) -> None:
        """Добавить последовательность разовых ответов (FIFO) для сценариев сбоев и повторов."""
        with self._lock:
            self._queue.extend(responses)

    def set_default_response(self, response: FakeResponse | None) -> None:
        """Задать постоянный ответ по умолчанию (перекрывает расписание, если задан)."""
        with self._lock:
            self._default_response = response

    def reset(self) -> None:
        """Очистить настроенные ответы, расписания и журнал запросов."""
        with self._lock:
            self._schedules.clear()
            self._queue.clear()
            self._default_response = None
            self._requests.clear()

    def _next_response(self, request: RecordedRequest) -> FakeResponse:
        with self._lock:
            self._requests.append(request)
            if self._queue:
                return self._queue.popleft()
            if self._default_response is not None:
                return self._default_response
            match = _SCHEDULE_PATH.fullmatch(request.path)
            if request.method == "GET" and match:
                space_id = unquote(match.group(1))
                slots = self._schedules.get(space_id, [])
                return FakeResponse.json_ok(space_id, slots)
            return FakeResponse.error(404, code="NOT_FOUND", message="Route not found")

    def start(self) -> FakeScheduleServer:
        if self._server is not None:
            return self
        self._stop_event.clear()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                parsed = urlsplit(self.path)
                recorded = RecordedRequest(
                    method=self.command,
                    path=parsed.path,
                    query=parsed.query,
                    headers={k.lower(): v for k, v in self.headers.items()},
                )
                response = fake._next_response(recorded)

                if response.delay_seconds > 0 and fake._stop_event.wait(response.delay_seconds):
                    return

                if response.drop_connection:
                    self.close_connection = True
                    return

                payload = _encode_body(response.body)
                if response.headers is None:
                    headers = {
                        "Content-Type": "application/json; charset=utf-8",
                        "X-Schedule-Contract": "v1",
                    }
                else:
                    headers = dict(response.headers)

                self.send_response(response.status)
                has_content_length = any(k.lower() == "content-length" for k in headers)
                for key, value in headers.items():
                    self.send_header(key, value)
                if not has_content_length:
                    self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if self.command != "HEAD" and payload:
                    if response.body_delay_seconds > 0 and fake._stop_event.wait(response.body_delay_seconds):
                        return
                    self.wfile.write(payload)

            do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _handle

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop_event.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        self._port = None

    def __enter__(self) -> FakeScheduleServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


def _encode_body(body: bytes | str | dict[str, Any] | list[Any] | None) -> bytes:
    if body is None:
        return b""
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    return json.dumps(body, ensure_ascii=False).encode("utf-8")
