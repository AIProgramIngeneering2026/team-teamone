"""CampusSpot HTTP entry point. Only clients certified by the gateway CA are accepted."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import ssl
from urllib.parse import urlsplit

from .api.errors import (
    PayloadTooLargeError, RouteNotFoundError, UnsupportedMediaTypeError,
    extract_gateway_context, invalid_field, map_exception_to_error, validate_idempotency_key,
)
from .job_api import BookingAPI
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
        try:
            path = urlsplit(self.path).path
            if self.command == "GET" and path == "/live":
                status, body = 200, {"status": "alive"}
            elif self.command == "GET" and path == "/ready":
                if self.server.api.store.is_ready():
                    status, body = 200, {"status": "ready"}
                else:
                    status, body = 503, {"status": "not_ready"}
            else:
                headers = self.headers.items()
                context = extract_gateway_context(headers)
                if path == "/jobs" and self.command == "POST":
                    key = validate_idempotency_key(headers)
                    status, body = self.server.api.create(context.user_id, context.role, key, self.read_body())
                else:
                    match = re.fullmatch(r"/jobs/([^/]{1,128})(/result)?", path)
                    if self.command != "GET" or not match:
                        raise RouteNotFoundError()
                    status, body = self.server.api.read(context.user_id, match[1], result=bool(match[2]))
        except Exception as exc:
            error = map_exception_to_error(exc)
            status, body = error.to_status_and_body()
            if status >= 500:
                self.log_error("request failed: %s", error.correlation_id)
        payload = json.dumps(body, ensure_ascii=True, sort_keys=True).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    do_GET = do_POST = dispatch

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
    args = parser.parse_args()
    if not args.db:
        parser.error("Provide --db or DATABASE_URL")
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
