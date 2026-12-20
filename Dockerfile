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
RUN sed -i 's/\r$//' /usr/local/bin/start-api
USER 10001:10001
EXPOSE 8443
CMD ["sh", "/usr/local/bin/start-api"]
