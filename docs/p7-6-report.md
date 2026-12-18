# Пункт 7.6 — разбор отказа внешнего расписания по журналу

## Сценарий и воспроизведение

Проверен сценарий создания брони аудитории `ROOM-301`. Fake-сервис расписания дважды отвечает HTTP `503`. Приложение делает две попытки запроса и возвращает клиенту HTTP `503` с кодом `EXTERNAL_SCHEDULE_UNAVAILABLE`.

Сценарий находится в тесте [`test_external_schedule_failure_logs_background_retries_and_job_error`](https://github.com/AIProgramIngeneering2026/team-teamone/blob/a37454faf729730189d95be1c1912614ee922d55/tests/test_observability.py#L310-L356). Для запуска из корня репозитория:

```bash
python -m pytest -q tests/test_observability.py::test_external_schedule_failure_logs_background_retries_and_job_error
```

Для вывода захваченных JSON-событий в консоль я временно добавил в конец теста локальной копии следующий код. Это диагностический вывод; его не нужно включать в коммит:

```python
for line in logs.raw_lines:
    event = json.loads(line)
    if event.get("event") in {
        "job_started",
        "schedule_attempt_finished",
        "job_finished",
    }:
        print(line)
```

После этого запускал тест с `-s`, чтобы pytest не скрывал напечатанные строки:

```bash
python -m pytest -s -q tests/test_observability.py::test_external_schedule_failure_logs_background_retries_and_job_error
```

Тест завершился успешно: `1 passed`. Фрагмент ниже — фактический вывод тестового запуска на commit `a37454faf729730189d95be1c1912614ee922d55`. Идентификаторы относятся к этой тестовой Job.

## Фрагмент журнала

```json
{"component": "dispatcher", "correlation_id": "req-15ae9aae2ae64109", "event": "job_started", "job_id": "4bf2319cdad8463895951d9cbc56fcca", "level": "INFO", "operation": "create_job", "space_category": "classroom", "status": "REQUESTED", "timestamp": "2026-12-18T09:33:53.755488Z"}
{"attempt": 1, "background": true, "component": "schedule_adapter", "correlation_id": "req-15ae9aae2ae64109", "duration_ms": 1.56, "error_code": "EXTERNAL_SCHEDULE_UNAVAILABLE", "event": "schedule_attempt_finished", "http_status": 503, "job_id": "4bf2319cdad8463895951d9cbc56fcca", "level": "WARNING", "operation": "fetch_schedule", "outcome": "retryable_error", "thread": "schedule-http", "timestamp": "2026-12-18T09:33:53.757771Z"}
{"attempt": 2, "background": true, "component": "schedule_adapter", "correlation_id": "req-15ae9aae2ae64109", "duration_ms": 1.2, "error_code": "EXTERNAL_SCHEDULE_UNAVAILABLE", "event": "schedule_attempt_finished", "http_status": 503, "job_id": "4bf2319cdad8463895951d9cbc56fcca", "level": "WARNING", "operation": "fetch_schedule", "outcome": "retryable_error", "thread": "schedule-http", "timestamp": "2026-12-18T09:33:53.759528Z"}
{"component": "dispatcher", "correlation_id": "req-15ae9aae2ae64109", "duration_ms": 4.88, "error_code": "EXTERNAL_SCHEDULE_UNAVAILABLE", "event": "job_finished", "job_id": "4bf2319cdad8463895951d9cbc56fcca", "level": "ERROR", "operation": "create_job", "outcome": "failed", "status": "CANCELLED", "timestamp": "2026-12-18T09:33:53.760366Z", "tool_name": "conflict_check"}
```

У всех четырёх событий совпадают `correlation_id` и `job_id`. Журнал показывает две попытки `fetch_schedule`, затем завершение Job со статусом `CANCELLED` и кодом `EXTERNAL_SCHEDULE_UNAVAILABLE`.

## Подтверждённые факты

- Тест настраивает `FakeScheduleServer` на два ответа HTTP `503` и отправляет запрос создания брони для `ROOM-301`.
- Проверка теста подтверждает ответ API HTTP `503` с кодом `EXTERNAL_SCHEDULE_UNAVAILABLE`.
- В журнале есть две попытки с `http_status: 503`, номерами `1` и `2`, одним `correlation_id` и одним `job_id`.
- Итоговое событие `job_finished` содержит `status: CANCELLED`, `outcome: failed` и `error_code: EXTERNAL_SCHEDULE_UNAVAILABLE`.
- Журнал относится к тесту с fake-сервисом. Он подтверждает реакцию приложения на заданный отказ, а не наличие реального сбоя у поставщика расписания.

## Что журнал не устанавливает

Этот журнал не объясняет внутреннюю причину HTTP `503` у реального поставщика: по нему нельзя определить, была ли это перегрузка, сбой его базы данных или иной отказ. Для проверки такого предположения нужны журналы и метрики поставщика на соответствующее время, а также его идентификатор запроса, если сервис его возвращает.

Воспроизведённый внешний вызов — `GET` расписания. Тест показывает локальные повторные запросы и итог Job, но не содержит журналов или состояния системы поставщика.
