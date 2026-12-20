FROM node:22-alpine AS ui
WORKDIR /ui
RUN npm install --ignore-scripts --no-audit --no-fund swagger-ui-dist@5

FROM python:3.12-slim-bookworm AS swagger
WORKDIR /app
COPY --from=ui /ui/node_modules/swagger-ui-dist/swagger-ui.css /ui/node_modules/swagger-ui-dist/swagger-ui-bundle.js ./
COPY docs/api/jobs-runtime.yaml docs/api/openapi.yaml swagger_gateway.py ./
USER 10001:10001
EXPOSE 8080
CMD ["python", "swagger_gateway.py"]

FROM python:3.12-slim-bookworm
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends openssl curl \
    && rm -rf /var/lib/apt/lists/*

# Драйвер PostgreSQL нужен для хранилища из 7.4.
RUN pip install --no-cache-dir 'psycopg[binary]>=3.2,<4'
COPY campusspot/ campusspot/
COPY migrations/ migrations/
COPY docker-start.sh /usr/local/bin/start-api
RUN sed -i 's/\r$//' /usr/local/bin/start-api \
    && install -d -o 10001 -g 10001 -m 0700 /run/gateway \
    && touch /run/gateway/.init
USER 10001:10001
EXPOSE 8443
CMD ["sh", "/usr/local/bin/start-api"]
