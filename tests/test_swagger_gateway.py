"""Проверка ответа Swagger-шлюза на границе с HTTP-клиентом."""

from http.client import HTTPConnection
from http.server import HTTPServer
from threading import Thread
from unittest.mock import patch

import pytest

from swagger_gateway import SwaggerHandler


@pytest.mark.parametrize("status, correlation_id", [
    (200, "req-success"),
    (503, "req-error"),
    (200, None),
])
def test_correlation_id_from_api(status, correlation_id):
    # Подменяем только TLS-соединение с API. Шлюз сам читает и выдаёт заголовки.
    with patch("swagger_gateway.ssl.create_default_context"), \
            patch("swagger_gateway.HTTPSConnection") as connection:
        response = connection.return_value.getresponse.return_value
        response.status = status
        response.read.return_value = b'{"status":"test"}'
        response.getheader.side_effect = {"X-Correlation-ID": correlation_id}.get

        with HTTPServer(("127.0.0.1", 0), SwaggerHandler) as server:
            server.timeout = 3
            thread = Thread(target=server.handle_request)
            thread.start()
            client = HTTPConnection(*server.server_address, timeout=3)
            try:
                client.request("GET", "/ready")
                result = client.getresponse()
                assert result.status == status
                assert result.read() == response.read.return_value
                assert result.getheader("X-Correlation-ID") == correlation_id
            finally:
                client.close()
                thread.join()
