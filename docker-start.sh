#!/bin/sh
set -eu
umask 077
export PGPASSWORD="$(cat /run/db-auth/password)"

# Изолированные сертификаты стенда. Пересоздаются при каждом старте API.
mkdir -p /tmp/tls
cd /tmp/tls
for name in localhost gateway
do
    names="DNS:$name"
    if [ "$name" = localhost ]; then names="$names,DNS:api"; fi
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
        -noenc -days 30 -subj "/CN=$name" -addext "subjectAltName=$names" \
        -keyout "$name.key" -out "$name.crt"
done
# Шлюзу нужны только клиентская пара и открытый сертификат сервера.
cp gateway.crt gateway.key localhost.crt /run/gateway/
cd /app
exec python -m campusspot.http_api --host 0.0.0.0 --port 8443 \
    --cert /tmp/tls/localhost.crt --key /tmp/tls/localhost.key \
    --gateway-ca /tmp/tls/gateway.crt
