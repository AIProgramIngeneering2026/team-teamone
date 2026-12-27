"""Общий HTTP-клиент и локальный сервер для проверок Jobs API."""
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from threading import Thread

from campusspot.http_api import BookingHandler
from campusspot.job_api import BookingAPI
from campusspot.limit_check import FixedClock
from campusspot.storage import DEFAULT_MIGRATIONS_DIR, apply_migrations_to_path

BODY = {"space_id": "CW-10", "start_time": "2030-01-01T09:00:00Z",
        "end_time": "2030-01-01T10:00:00Z"}
HEADERS = {"X-User-Id": "alice", "X-User-Role": "student",
           "Content-Type": "application/json", "Idempotency-Key": "booking-1"}


@contextmanager
def running(db, *, schedule=None, advisor=None, migrations_dir=DEFAULT_MIGRATIONS_DIR):
    clock = FixedClock(datetime(2029, 1, 1, tzinfo=timezone.utc))
    apply_migrations_to_path(db, migrations_dir)
    with ThreadingHTTPServer(("127.0.0.1", 0), BookingHandler) as server:
        server.api = BookingAPI(db, clock=clock, schedule=schedule, advisor=advisor)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            worker.join()


def request(port, method="POST", path="/jobs", body=BODY, headers=HEADERS):
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        payload = json.dumps(body) if method == "POST" and body is not None else None
        conn.request(method, path, payload, headers)
        response = conn.getresponse()
        assert response.headers.get_content_type() == "application/json"
        assert response.getheader("Cache-Control") == "no-store"
        raw = response.read()
        if method == "HEAD":
            assert raw == b""
            return response.status, None
        return response.status, json.loads(raw)
    finally:
        conn.close()
