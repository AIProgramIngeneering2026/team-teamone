#!/bin/sh
set -eu
umask 077
export PGPASSWORD="$(cat /run/db-auth/password)"

# Изолированные сертификаты стенда. Пересоздаются при каждом старте API.
mkdir -p /tmp/tls
cd /tmp/tls
for name in localhost gateway
do
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
        -noenc -days 30 -subj "/CN=$name" -addext "subjectAltName=DNS:$name" \
        -keyout "$name.key" -out "$name.crt"
done
cd /app
exec python -m campusspot.http_api --host 0.0.0.0 --port 8443 \
    --cert /tmp/tls/localhost.crt --key /tmp/tls/localhost.key \
    --gateway-ca /tmp/tls/gateway.crt
