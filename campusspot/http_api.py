"""CampusSpot HTTP entry point. Only clients certified by the gateway CA are accepted."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import re
import ssl
from time import monotonic
from urllib.parse import urlsplit

from .api.errors import (
    PayloadTooLargeError, RouteNotFoundError, UnsupportedMediaTypeError,
    extract_gateway_context, invalid_field, map_exception_to_error, validate_idempotency_key,
)
from .job_api import BookingAPI
from .observability import (
    configure_logging, emit_event, request_context, resolve_correlation_id,
)
from .schedule_adapter import (
    DEFAULT_SCHEDULE_TIMEOUT_SECONDS,
    DEFAULT_SCHEDULE_TOTAL_TIMEOUT_SECONDS,
    HttpScheduleAdapter,
)
from .storage import migrate_database


def unique_object(pairs):
    obj = {}
    for name, value in pairs:
        if name in obj:
            raise invalid_field("")
        obj[name] = value
    return obj


_JOB_PATH = re.compile(r"/jobs/([^/]{1,128})(/result|/proposal|/proposal/decision)?")
_JOB_OPERATIONS = {
    ("GET", None): "read_job",
    ("GET", "/result"): "read_job_result",
    ("POST", "/proposal"): "analyze_job",
    ("GET", "/proposal"): "get_job_proposal",
    ("POST", "/proposal/decision"): "decide_job_proposal",
}


def _detect_operation(method: str, path: str) -> str:
    if method == "GET" and path == "/live":
        return "liveness"
    if method == "GET" and path == "/ready":
        return "readiness"
    if path == "/jobs" and method == "POST":
        return "create_job"
    match = _JOB_PATH.fullmatch(path)
    if match:
        return _JOB_OPERATIONS.get((method, match[2]), "unknown")
    return "unknown"


def create_booking_api(
    db_path,
    *,
    schedule_url=None,
    clock=None,
    schedule_timeout_seconds=DEFAULT_SCHEDULE_TIMEOUT_SECONDS,
    schedule_total_timeout_seconds=DEFAULT_SCHEDULE_TOTAL_TIMEOUT_SECONDS,
):
    schedule = None
    if schedule_url:
        schedule = HttpScheduleAdapter(
            schedule_url,
            timeout_seconds=schedule_timeout_seconds,
            total_timeout_seconds=schedule_total_timeout_seconds,
        )
    return BookingAPI(db_path, clock=clock, schedule=schedule)


class BookingHandler(BaseHTTPRequestHandler):
    def header(self, name):
        values = self.headers.get_all(name, [])
        return values[0] if len(values) == 1 else None

    def dispatch(self):
        started = monotonic()
        headers = list(self.headers.items())
        correlation_id = resolve_correlation_id(headers)
        path = urlsplit(self.path).path
        operation = _detect_operation(self.command, path)
        error_code = None

        with request_context(correlation_id):
            try:
                if operation == "liveness":
                    status, body = 200, {"status": "alive"}
                elif operation == "readiness":
                    if self.server.api.store.is_ready():
                        status, body = 200, {"status": "ready"}
                    else:
                        status, body = 503, {"status": "not_ready"}
                elif path == "/jobs" and self.command == "POST":
                    context = extract_gateway_context(headers)
                    key = validate_idempotency_key(headers)
                    status, body = self.server.api.create(
                        context.user_id, context.role, key, self.read_body()
                    )
                else:
                    context = extract_gateway_context(headers)
                    match = _JOB_PATH.fullmatch(path)
                    if not match or operation == "unknown":
                        raise RouteNotFoundError()
                    job_id = match[1]
                    if operation == "analyze_job":
                        status, body = self.server.api.analyze(context, job_id)
                    elif operation == "get_job_proposal":
                        status, body = self.server.api.read_proposal(context, job_id)
                    elif operation == "decide_job_proposal":
                        status, body = self.server.api.decide(context, job_id, self.read_body())
                    else:
                        status, body = self.server.api.read(
                            context.user_id, job_id, result=operation == "read_job_result"
                        )
            except Exception as exc:
                error = map_exception_to_error(exc, correlation_id=correlation_id)
                status, body = error.to_status_and_body()
                error_code = error.code
                if status >= 500:
                    self.log_error("request failed: %s", error.correlation_id)
            else:
                if status >= 400 and isinstance(body, dict):
                    code_val = body.get("code")
                    if isinstance(code_val, str):
                        error_code = code_val

            payload = json.dumps(body, ensure_ascii=True, sort_keys=True).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Correlation-ID", correlation_id)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

            level = (
                logging.ERROR
                if status >= 500
                else (logging.WARNING if status >= 400 else logging.INFO)
            )
            emit_event(
                "http_request_finished",
                level=level,
                component="http_api",
                operation=operation,
                http_method=self.command,
                http_status=status,
                outcome="ok" if status < 400 else "error",
                error_code=error_code,
                duration_ms=round((monotonic() - started) * 1000, 2),
            )

    do_GET = do_POST = dispatch

    def log_request(self, code="-", size="-"):
        # Стандартный access log печатает URL вместе с секретами из query.
        # Статус и длительность уже есть в http_request_finished.
        pass

    def send_error(self, code, message=None, explain=None):
        if code == 501:
            self.dispatch()
        else:
            super().send_error(code, message, explain)

    def read_body(self):
        if self.headers.get_content_type() != "application/json":
            raise UnsupportedMediaTypeError()
        size = self.header("Content-Length") or ""
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]+", size):
            raise invalid_field("Content-Length", "header")
        size = size.lstrip("0") or "0"
        if len(size) > 5 or int(size) > 16384:
            raise PayloadTooLargeError()
        try:
            data = self.rfile.read(int(size))
            if len(data) != int(size):
                raise invalid_field("")
            return json.loads(data.decode("utf8"), object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            raise invalid_field("") from None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=os.getenv("DATABASE_URL"))
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--gateway-ca", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--schedule-url", default=None)
    parser.add_argument("--schedule-timeout", type=float, default=DEFAULT_SCHEDULE_TIMEOUT_SECONDS)
    parser.add_argument(
        "--schedule-total-timeout", type=float, default=DEFAULT_SCHEDULE_TOTAL_TIMEOUT_SECONDS,
    )
    parser.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    args = parser.parse_args()
    if not args.db:
        parser.error("Provide --db or DATABASE_URL")
    configure_logging(args.log_level)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=args.gateway_ca)
    tls.verify_mode = ssl.CERT_REQUIRED
    tls.load_cert_chain(args.cert, args.key)
    migrate_database(args.db)
    with ThreadingHTTPServer((args.host, args.port), BookingHandler) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.api = create_booking_api(
            args.db,
            schedule_url=args.schedule_url,
            schedule_timeout_seconds=args.schedule_timeout,
            schedule_total_timeout_seconds=args.schedule_total_timeout,
        )
        server.serve_forever()


if __name__ == "__main__":
    main()
