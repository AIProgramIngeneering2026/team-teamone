"""Локальный Swagger UI и тестовый mTLS-шлюз для стенда CampusSpot."""

import re
import ssl
from http.client import HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).parent
TLS = Path("/run/gateway")
ASSETS = {
    "/jobs-runtime.yaml": "application/yaml",
    "/openapi.yaml": "application/yaml",
    "/swagger-ui.css": "text/css",
    "/swagger-ui-bundle.js": "text/javascript",
}
INDEX = b"""<!doctype html>
<html lang="ru"><meta charset="utf-8"><title>CampusSpot | Swagger UI</title>
<link rel="stylesheet" href="/swagger-ui.css">
<div id="swagger-ui"></div>
<script src="/swagger-ui-bundle.js"></script>
<script>
SwaggerUIBundle({url: "/jobs-runtime.yaml", dom_id: "#swagger-ui",
                 validatorUrl: null, deepLinking: true});
</script></html>"""


def api_request(method, path, headers, body):
    # API обновляет сертификаты при рестарте. Не кэшируем старую пару.
    context = ssl.create_default_context(cafile=str(TLS / "localhost.crt"))
    context.load_cert_chain(TLS / "gateway.crt", TLS / "gateway.key")
    conn = HTTPSConnection("api", 8443, context=context, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, response.read(), response.getheader("X-Correlation-ID")
    finally:
        conn.close()


class SwaggerHandler(BaseHTTPRequestHandler):
    def reply(self, status, data, mime="application/json", *, correlation_id=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        if correlation_id:
            self.send_header("X-Correlation-ID", correlation_id)
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self):
        # Не даём сторонней странице делать запросы от имени тестового шлюза.
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if not re.fullmatch(r"(localhost|127\.0\.0\.1)(:\d+)?", host) or (
            origin is not None and origin != "http://" + host
        ):
            return self.send_error(403)

        path = self.path.partition("?")[0]
        body = None
        if self.command == "GET":
            if path == "/":
                return self.reply(200, INDEX, "text/html; charset=utf-8")
            if path in ASSETS:
                return self.reply(200, (ROOT / path[1:]).read_bytes(), ASSETS[path])
            if not re.fullmatch(r"/(live|ready|jobs/[^/]{1,128}(/result|/proposal)?)", path):
                return self.send_error(404)
        elif re.fullmatch(r"/jobs/[^/]{1,128}/proposal", path):
            if origin is None:
                return self.send_error(403)
        elif path == "/jobs" or re.fullmatch(r"/jobs/[^/]{1,128}/proposal/decision", path):
            if origin is None or self.headers.get_content_type() != "application/json":
                return self.send_error(403)
            size = self.headers.get("Content-Length", "")
            if "Transfer-Encoding" in self.headers or not re.fullmatch(r"[0-9]{1,8}", size):
                return self.send_error(400)
            if int(size) > 16384:
                return self.send_error(413)
            body = self.rfile.read(int(size))
        else:
            return self.send_error(404)

        names = ("X-User-Id", "X-User-Role", "Idempotency-Key", "Content-Type", "X-Correlation-ID")
        if any(len(self.headers.get_all(name, [])) > 1 for name in names):
            return self.send_error(400)
        headers = {name: self.headers[name] for name in names if name in self.headers}
        try:
            status, data, correlation_id = api_request(self.command, path, headers, body)
        except (OSError, HTTPException):
            return self.reply(502, b'{"error":"API unavailable"}')
        self.reply(status, data, correlation_id=correlation_id)

    do_GET = do_POST = dispatch


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), SwaggerHandler).serve_forever()
