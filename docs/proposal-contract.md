# Контракт предложения агента и решения оператора (Практика 8)

Документ описывает контракт подключения агента через интерфейс `Tool`, закрытый перечень рекомендаций, правила проверки ответа и HTTP-операции анализа и фиксации решения оператора. Машиночитаемая спецификация HTTP-операций и схем закреплена в `docs/api/openapi.yaml`.

---

## 1. Контракт Tool (`booking_advisor`)

* **Ключ регистрации в `Registry`:** `"booking_advisor"`
* **Интерфейс:** существующий `Tool` из `campusspot/tool_contract.py` (`execute(params: ToolParams) -> ToolResult`).

### Вход `ToolParams`
Сервис формирует `ToolParams` из завершённой `Job` со следующими ограничениями:
* `user_id` всегда передаётся как `"redacted"` (идентификатор заявителя агенту не раскрывается);
* в `params.extra["advisor_context"]` передаётся словарь **строго из 11 разрешённых полей**:

| Поле | Тип | Описание |
|---|---|---|
| `job_id` | `string` | Идентификатор завершённой заявки |
| `job_status` | `string` | Итоговый статус: `CONFIRMED`, `CANCELLED`, `USED` или `EXPIRED` |
| `space_id` | `string` | Идентификатор помещения (например, `ROOM-301`) |
| `space_category` | `string` | Категория помещения (`coworking`, `project_zone`, `classroom`, `lab`, `conference_hall`) |
| `role` | `string` | Роль инициатора брони (`student`, `group_lead`, `teacher`, `special_staff`, `admin`) |
| `start_time` | `string` | Начало брони в RFC 3339 (UTC) |
| `end_time` | `string` | Окончание брони в RFC 3339 (UTC) |
| `failed_tool` | `string \| null` | Имя инструмента, давшего отказ, либо `null` при успехе |
| `error_code` | `string \| null` | Код отказа последней проверки (например, `SPACE_UNAVAILABLE`, `EXTERNAL_SCHEDULE_TIMEOUT`) либо `null` |
| `checks_passed` | `integer` | Число успешно пройденных проверок в истории `Job` |
| `checks_total` | `integer` | Общее число проверок в истории `Job` |

### Выход `ToolResult`
Mock-агент возвращает `ToolResult(passed=True, tool_name="booking_advisor", details=<объект AgentAdvice>)`.
Код валидации проверяет `result.details` **до сохранения в БД**:
* допускаются только 4 ключа: `action`, `reason`, `evidence`, `confidence` (`additionalProperties: false`);
* любые дополнительные поля (в том числе попытки записать `decision`, `operator_decision`, `comment`, `auto_approve`, `status`, `job_status`) немедленно отклоняются с ошибкой `502 ADVISOR_INVALID_RESPONSE`.

---

## 2. Закрытый перечень рекомендаций и правила проверки

### Допустимые значения `action` (`ProposalAction`)
1. `offer_alternative_space` — предложить пользователю другое доступное помещение того же или разрешённого типа.
2. `verify_external_schedule` — сверить доступность внешнего сервиса учебного расписания перед ручным повтором.
3. `explain_access_policy` — разъяснить пользователю правила доступа по роли, лимиты длительности или времени.
4. `no_action_needed` — заявка завершена штатно, вмешательство дежурного не требуется.
5. `manual_review` — передать случай на ручной разбор диспетчеру кампуса.

### Обязательные инварианты ответа агента (`AgentAdvice`)
* `action` — строго одно из 5 значений списка выше.
* `reason` — непустая строка с хотя бы одним непробельным символом (`len(reason.strip()) >= 1`, `pattern: '\S'`, не длиннее 500 символов).
* `evidence` — непустой массив (`len >= 1`) объектов `{"field": "<ключ>", "value": <значение>}` без лишних полей; для **каждого** элемента ключ `field` должен присутствовать в `advisor_context`, а `value` должно точно совпадать с переданным значением (`advisor_context[field] == value` с учётом типа).
* `confidence` — число (`int` или `float`, не `bool`) в диапазоне `0 <= confidence <= 1` включительно.
* **Раздельное хранение и согласованность статуса:** ответ агента (`agent_output`) и решение человека (`operator_decision`) хранятся в разных таблицах (`job_proposals` и `proposal_decisions`) и возвращаются в отдельных полях ответа API. Даже при `confidence == 1.0` начальный статус предложения — `PENDING_DECISION`. В ответе `ProposalRecord` всегда выполняется инвариант:
  * `status == "PENDING_DECISION"` ↔ `operator_decision == null`;
  * `status == "ACCEPTED"` ↔ `operator_decision.decision == "accept"`;
  * `status == "REJECTED"` ↔ `operator_decision.decision == "reject"`.

---

## 3. Примеры входа, ответа mock-агента и взаимодействия оператора

### Пример 1: Отказ из-за занятого слота (`CANCELLED` / `SPACE_UNAVAILABLE`)

**Вход (`advisor_context`):**
```json
{
  "job_id": "job-402",
  "job_status": "CANCELLED",
  "space_id": "ROOM-301",
  "space_category": "classroom",
  "role": "teacher",
  "start_time": "2026-12-22T05:00:00+00:00",
  "end_time": "2026-12-22T06:30:00+00:00",
  "failed_tool": "conflict_check",
  "error_code": "SPACE_UNAVAILABLE",
  "checks_passed": 2,
  "checks_total": 3
}
```

**Корректный ответ mock-агента (`AgentAdvice`):**
```json
{
  "action": "offer_alternative_space",
  "reason": "Аудитория ROOM-301 занята на выбранный интервал. Дежурный может предложить свободную аудиторию категории classroom.",
  "evidence": [
    {"field": "error_code", "value": "SPACE_UNAVAILABLE"},
    {"field": "space_id", "value": "ROOM-301"},
    {"field": "space_category", "value": "classroom"}
  ],
  "confidence": 0.85
}
```

### Пример 2: Успешная заявка (`CONFIRMED`)

**Корректный ответ mock-агента (`AgentAdvice`):**
```json
{
  "action": "no_action_needed",
  "reason": "Бронь подтверждена после прохождения всех обязательных проверок. Дополнительных действий дежурного не требуется.",
  "evidence": [
    {"field": "job_status", "value": "CONFIRMED"},
    {"field": "checks_passed", "value": 3}
  ],
  "confidence": 0.95
}
```

---

## 4. Операции HTTP API

Все три операции доступны только роли `admin` (`X-User-Id` + `X-User-Role: admin` от доверенного mTLS-шлюза), не требуют заголовка `Idempotency-Key` и не изменяют исходную `Job`.

| Метод и путь | Назначение | Успешный статус | Основные ошибки |
|---|---|---|---|
| `POST /jobs/{id}/proposal` | Запросить анализ завершённой `Job` (или вернуть уже сохранённое предложение для этой попытки без повторного вызова агента). Тело запроса и `Content-Type: application/json` не требуются. | `201 Created` (создано) / `200 OK` (уже существует) | `403 ACCESS_DENIED`, `404 JOB_NOT_FOUND`, `409 JOB_NOT_COMPLETED`, `502 ADVISOR_INVALID_RESPONSE`, `504 ADVISOR_TIMEOUT` |
| `GET /jobs/{id}/proposal` | Прочитать сохранённое предложение и решение оператора (`operator_decision: null`, пока решение не принято). | `200 OK` | `403 ACCESS_DENIED`, `404 JOB_NOT_FOUND`, `404 PROPOSAL_NOT_FOUND` |
| `POST /jobs/{id}/proposal/decision` | Зафиксировать окончательное решение оператора (`accept` / `reject`) с `proposal_id` и обязательным комментарием (`Content-Type: application/json`). | `200 OK` | `400 VALIDATION_ERROR`, `403 ACCESS_DENIED`, `404 JOB_NOT_FOUND`, `404 PROPOSAL_NOT_FOUND`, `409 DECISION_CONFLICT` |

### Пример запроса решения оператора (`POST /jobs/job-402/proposal/decision`)

```json
{
  "proposal_id": "prop-9f2a1c4b",
  "decision": "accept",
  "comment": "Предложу преподавателю свободную аудиторию ROOM-204 на это же время."
}
```

### Пример ответа сервиса (`200 OK` от `POST /jobs/job-402/proposal/decision` и `GET /jobs/job-402/proposal`)

```json
{
  "proposal_id": "prop-9f2a1c4b",
  "job_id": "job-402",
  "status": "ACCEPTED",
  "created_at": "2026-12-22T09:00:00+00:00",
  "agent_output": {
    "action": "offer_alternative_space",
    "reason": "Аудитория ROOM-301 занята на выбранный интервал. Дежурный может предложить свободную аудиторию категории classroom.",
    "evidence": [
      {"field": "error_code", "value": "SPACE_UNAVAILABLE"},
      {"field": "space_id", "value": "ROOM-301"},
      {"field": "space_category", "value": "classroom"}
    ],
    "confidence": 0.85
  },
  "operator_decision": {
    "decision": "accept",
    "comment": "Предложу преподавателю свободную аудиторию ROOM-204 на это же время.",
    "decided_by": "operator-1",
    "decided_at": "2026-12-22T09:05:00+00:00"
  }
}
```

### Правила повтора и конфликтов для решения оператора
* Пока предложение не создано (или передан неизвестный/чужой `proposal_id`), запись решения возвращает `404 PROPOSAL_NOT_FOUND`.
* Поле `comment` обязано содержать хотя бы один непробельный символ (`len(comment.strip()) >= 1`, `pattern: '\S'`); пустая или состоящая из пробелов строка отклоняется с `400 VALIDATION_ERROR`.
* Первое сохранённое решение окончательно; сервер фиксирует `decided_at` по своим часам.
* Заголовок `Idempotency-Key` не требуется: повторный запрос с теми же `proposal_id`, `decision` и `comment` (например, при потере ответа) возвращает `200 OK` с прежними данными и первоначальным `decided_at`.
* Попытка изменить `decision` или `comment` после сохранения возвращает `409 DECISION_CONFLICT`.

---

## 5. Коды ошибок (единый формат `Error` из `docs/api/openapi.yaml`)

| HTTP | Код | Когда возвращается |
|---|---|---|
| `400` | `VALIDATION_ERROR` | Пустой или состоящий из пробелов `comment`, недопустимое значение `decision`, лишние или отсутствующие поля тела |
| `403` | `ACCESS_DENIED` | Отсутствует/некорректен контекст шлюза или роль отлична от `admin` |
| `404` | `JOB_NOT_FOUND` | Заявка с указанным `id` не найдена |
| `404` | `PROPOSAL_NOT_FOUND` | Для `Job` ещё нет предложения либо переданный `proposal_id` не относится к этой `Job` |
| `409` | `JOB_NOT_COMPLETED` | Заявка ещё выполняется (`REQUESTED`), анализ до завершения запрещён |
| `409` | `DECISION_CONFLICT` | Решение по предложению уже зафиксировано с другим выбором или комментарием |
| `502` | `ADVISOR_INVALID_RESPONSE` | Ответ агента нарушает схему, содержит запрещённое действие, выдуманный факт в `evidence`, уверенность вне `[0, 1]` или попытку подменить решение/статус |
| `504` | `ADVISOR_TIMEOUT` | Истёк таймаут ожидания ответа агента; предложение не сохраняется, анализ можно повторить |
