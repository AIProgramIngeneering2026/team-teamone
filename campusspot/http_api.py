"""CampusSpot HTTP entry point. Only clients certified by the gateway CA are accepted."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import ssl
from urllib.parse import urlsplit

from .api_store import BookingStore, migrate_booking_store
from .job_api import ApiError, BookingAPI, ROLES, invalid
from .registry import UnknownOperation


def unique_object(pairs):
    obj = {}
    for name, value in pairs:
        if name in obj:
            raise invalid("")
        obj[name] = value
    return obj


class BookingHandler(BaseHTTPRequestHandler):
    def header(self, name):
        values = self.headers.get_all(name, [])
        return values[0] if len(values) == 1 else None

    def dispatch(self):
        try:
            user = self.header("X-User-Id")
            role = self.header("X-User-Role")
            if not user or not user.strip() or len(user) > 128 or role not in ROLES:
                raise ApiError(403, "ACCESS_DENIED", "Требуется контекст пользователя шлюза.")
            path = urlsplit(self.path).path
            if path == "/jobs" and self.command == "POST":
                key = self.header("Idempotency-Key") or ""
                if not re.fullmatch(r"[A-Za-z0-9._~-]{1,64}", key):
                    raise invalid("Idempotency-Key", "header")
                status, body = self.server.api.create(user, role, key, self.read_body())
            else:
                match = re.fullmatch(r"/jobs/([^/]{1,128})(/result)?", path)
                if self.command != "GET" or not match:
                    raise ApiError(404, "NOT_FOUND", "Операция не найдена.")
                status, body = self.server.api.read(user, match[1], result=bool(match[2]))
        except ApiError as error:
            status, body = error.status, error.body
        except UnknownOperation:
            error = ApiError(400, "UNKNOWN_OPERATION", "Обязательная проверка отсутствует.")
            status, body = error.status, error.body
        except Exception:
            error = ApiError(500, "INTERNAL_ERROR", "Не удалось обработать запрос.")
            self.log_error("request failed: %s", error.body["correlation_id"])
            status, body = error.status, error.body
        payload = json.dumps(body, ensure_ascii=True, sort_keys=True).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = dispatch

    def read_body(self):
        if self.headers.get_content_type() != "application/json":
            raise ApiError(415, "UNSUPPORTED_MEDIA_TYPE", "Передайте JSON.")
        size = self.header("Content-Length") or ""
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]+", size):
            raise invalid("Content-Length", "header")
        size = size.lstrip("0") or "0"
        if len(size) > 5 or int(size) > 16384:
            raise ApiError(413, "PAYLOAD_TOO_LARGE", "Тело превышает 16 КиБ.")
        try:
            data = self.rfile.read(int(size))
            if len(data) != int(size):
                raise invalid("")
            return json.loads(data.decode("utf8"), object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            raise invalid("") from None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--gateway-ca", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    args = parser.parse_args()
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=args.gateway_ca)
    tls.verify_mode = ssl.CERT_REQUIRED
    tls.load_cert_chain(args.cert, args.key)
    migrate_booking_store(args.db)
    with ThreadingHTTPServer((args.host, args.port), BookingHandler) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.api = BookingAPI(BookingStore(args.db))
        server.serve_forever()


if __name__ == "__main__":
    main()
