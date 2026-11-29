# E-040 · HTTP и отображение состояния

Целевой контракт E040-00A. Все пути имеют префикс `/api/v1`. Существующие обязательные поля, типы, доменный ID и формат ошибок сохраняются. Новые поля ответа добавочны. Примеры содержат синтетические идентификаторы. Источники стабильного поведения — `app/schemas.py`, `app/routers/{validation,lab,understanding,monitoring,knowledge,system}.py`, `app/{deps,rbac,errors}.py`. Автомат и финансовые состояния определены в [контракте](E040-CONTRACT.md).

## Матрица маршрутов

| Метод и путь | Ответ, изменения E-040 | Доступ |
|---|---|---|
| POST /personas/{id}/validations с прежним kind check/final; POST /personas/{id}/lab/runs | 202 ValidationRunOut / LabRunOut, существующий или новый run и operation. GET /personas/{id}/validations, /validations/{rid}, /personas/{id}/lab и /personas/{id}/lab/runs/{rid} возвращают 200 и тот же run в прежнем контейнере. Относительный /validations/{rid} относится к этой же персоне. | Видимость персоны и persona.read_all; запуск и разрешение повтора также persona.edit. |
| POST /topics/{id}/understanding | 202 UnderstandingRunOut. GET по тому же пути — 200 overview с latest, GET с /{rid} — 200 run. Apply отдельно, с существующей проверкой актуальности. | Видимость темы и topic.read_all; запуск/повтор также topic.edit. |
| POST /topics/{id}/monitoring/run | 202 RunOut. GET /topics/{id}/monitoring/runs — список; GET /monitoring/runs/{rid} — 200 единичный отчёт. Настройки по /topics/{id}/monitoring без изменений. partial и skipped по-прежнему доменные исходы. | Для маршрутов темы monitor.read, topic.read_all и видимость темы; для GET единичного прогона сохраняется monitor.read согласно текущему маршруту. Для запуска/повтора применить полный guard ручного запуска, включая monitor.manage и проверку состояния темы. |
| GET /personas/{id}/consistency | 200 SignalOut с operation. В режиме очереди чтение чистое. Для нового сохранённого поколения сигнал заказывает запись изменения паспорта. Без сигнала и допущенного намерения вернуть unavailable; pending только при наличии разрешённого незавершённого расчёта. При unknown/failed — ready с level=error и причиной в operation. | Чтение persona.read_all и видимость; явный платный повтор требует также persona.edit. |
| POST /knowledge/files, /knowledge/urls, /knowledge/texts; GET /knowledge/{id}, GET /knowledge | Прежние 201 KnowledgeItemDetail и 200 detail/page соответственно. operation описывает только индексацию указанного поколения. Создание материалов и сам импорт не превращаются в job E-040. | Исходные проверки knowledge.add, knowledge.read и доступа к материалу/темам. |
| POST /knowledge/reindex?all=false; GET /knowledge/index-status | Прежние 200 с {"queued":n} и IndexStatusOut. Счётчик при повторе ключа — из исходного приёма. Batch фиксирует список материалов/поколений; при блокировке unknown на выбранном элементе вернуть 409 до постановки всего batch. Для разового явного повтора конкретного индекса используется маршрут операции. | knowledge.manage для запуска и разрешения повтора индекса, knowledge.read для чтения. |
| GET /integrations/status; POST /integrations/queue/check | 200 прежнего формата, в список добавляется queue. Проверка — ограниченный служебный ping Redis и обоих назначенных worker, проверка свежести обслуживания по БД. При недоступности компонента HTTP 200 с ok=false, verified=false и безопасным сообщением. | Авторизованный пользователь для списка; integrations.diagnose и CSRF для активной проверки. |
| GET /jobs/status | 200 агрегированной диагностики, формат ниже. Только чтение БД. | audit.read; разрешение на аудит не даёт права на оплачиваемый повтор. |
| POST /jobs/{operation_id}/retry | 202 с ID новой операции и ссылкой на доменный объект. Требуются подтверждение риска, причина, версия состояния и Idempotency-Key. GET для подтверждения повтора отсутствует. | Наследует чтение объекта, право запуска по виду и все текущие доменные ограничения, включая архив, бюджет и актуальность входа. Объединение прав совмещённых ролей штатное. |
| GET /ready; GET /health | 200 прежнего формата при доступной БД для ready; при недоступной БД ready возвращает 503 not_ready. Health остаётся проверкой процесса. Отказ брокера виден в диагностике. | Текущий доступ. |

### Общий фрагмент operation

Поле `operation: OperationView | null` добавляется к представлению доменного прогона, сигнала и элемента знаний (включая вложенные runs/latest/items). null — отсутствует запись очереди, например, исторический отчёт или skipped до постановки. Для одного поколения индекса/сигнала показывается последний связанный запуск, сервер хранит всю цепочку. У validation.is_current совпадение hash сохраняет старую семантику. Допуск активации фронтенд получает от activation-check и ответа activate; совпадение hash и техническое done не заменяют этот контракт.

| Поле OperationView | Тип и смысл |
|---|---|
| id, parent_id, kind | UUID, UUID или null, одно из validation/lab/understanding/monitor/index/signal |
| state, revision | Семь значений state из автомата; revision — целое ≥1, меняется при смене состояния, разрешении повтора или значимой сверке. Heartbeat не инвалидирует диалог подтверждения. |
| attempt, max_attempts, queued_at, next_attempt_at | Целые ≥0 и ≥1; UTC RFC3339 для принятия и срока retry (иначе null). Для held время постановки может быть null. |
| reason_code, message | Строки или null. Машинные коды: legacy_held, retry_scheduled, payment_outcome_unknown, retry_exhausted, input_changed, provider_rejected, invalid_result, model_mismatch, worker_interrupted, operation_failed. Клиент отображает безопасный текст сервера и умеет показать неизвестный код. |
| can_authorize_retry | Boolean для текущего сотрудника, true только если unknown, нет потомка и проходят текущие права/guards. Сервер перепроверяет под блокировкой. |

Доменные run.status: queued/retry → queued, running → running, unknown/failed → failed с error, done → доменный результат. При переходе unknown закрыть текущий доменный прогон как failed атомарно. Поздняя квитанция не переписывает закрытый отчёт: это защищено в существующих миграциях 0003, 0004, 0007 и 0009. Для held вернуть сохранённый исходный доменный статус и operation.state=held, остановить опрос; штатные expire_stuck не меняют его при чтении. Для индекса queued/running/retry → pending, unknown/failed → failed с index_error, done → ok/skipped. Для сигнала незавершённая работа → pending; результат и неизвестность — по матрице выше. Просмотр исторической записи всегда без побочных эффектов.

Полный пример ответа на POST обычной проверки, 202:

```json
{
  "id": "11000000-0000-4000-8000-000000000001",
  "version_id": "22000000-0000-4000-8000-000000000001",
  "content_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "kind": "check", "status": "queued", "model": "fixture-check", "summary": null,
  "critical_count": 0, "warning_count": 0, "info_count": 0, "error": null,
  "started_by": {"id": "33000000-0000-4000-8000-000000000001", "display_name": "Тестовый редактор"},
  "created_at": "2026-11-25T12:00:00Z", "finished_at": null, "issues": [], "is_current": true,
  "operation": {
    "id": "44000000-0000-4000-8000-000000000001", "parent_id": null, "kind": "validation",
    "state": "queued", "revision": 1, "attempt": 0, "max_attempts": 3,
    "queued_at": "2026-11-25T12:00:00Z", "next_attempt_at": null,
    "reason_code": null, "message": null, "can_authorize_retry": false
  }
}
```

Пример значения operation в последующем GET этого прогона с доменным status=failed:

```json
{
  "id": "44000000-0000-4000-8000-000000000001", "parent_id": null, "kind": "validation",
  "state": "unknown", "revision": 3, "attempt": 1, "max_attempts": 3,
  "queued_at": "2026-11-25T12:00:00Z", "next_attempt_at": null,
  "reason_code": "payment_outcome_unknown", "message": "Ответ провайдера потерян. Возможна оплата.",
  "can_authorize_retry": true
}
```

### Намерение, ошибки и явное согласие

Для четырёх POST запуска прогонов и reindex новый web посылает `Idempotency-Key: <UUID>`. Один ключ на пользовательское действие сохраняется через сетевой повтор/обновление вкладки до получения результата. Для retry заголовок обязателен. Сфера ключа — сотрудник + ключ, отпечаток включает метод, канонические путь/параметры/тело; изменение области или тела с тем же ключом даёт 409 idempotency_conflict. Права проверяются и при повторном чтении по ключу. Идентичное намерение возвращает исходный HTTP-код и идентичность принятого результата с текущим состоянием; для batch — сохранённый счётчик. Поиск существующего ключа выполняется до проверки устаревшей revision/исчерпанного разрешения. Ключ не удаляется, пока сохраняется операция; при архивировании сохраняется запись, предотвращающая поздний replay.

Для старого клиента без ключа первый start по новому доменному входу принимается; активный прогон повторно возвращается. Для повторного старта после завершения того же входа, когда нельзя различить запоздалую доставку HTTP и осознанный новый запуск, возвращается 409 intent_key_required; новый web даёт новому действию новый ключ. Для batch старое намерение сопоставляется с сохранённой областью reindex и параметрами до повторного выбора динамического набора. Через обычный start, изменение ключа, старый UI или запуск расписания нельзя разрешить неизвестный расход.

Подтверждение начинается с чтения доменного GET. Сотрудник видит риск возможного двойного списания, вводит причину и выбирает «Разрешить повтор с возможной оплатой». Заголовки — cookie-сессия, X-CSRF-Token, Idempotency-Key. Для POST /jobs/44000000-0000-4000-8000-000000000001/retry:

```json
{"acknowledge_possible_charge": true, "expected_revision": 3, "reason": "Расход проверен вручную. Для работы требуется повторный результат."}
```

```json
{
  "operation_id": "44000000-0000-4000-8000-000000000002",
  "parent_id": "44000000-0000-4000-8000-000000000001",
  "kind": "validation", "domain_id": "11000000-0000-4000-8000-000000000002",
  "status_url": "/api/v1/personas/55000000-0000-4000-8000-000000000001/validations/11000000-0000-4000-8000-000000000002"
}
```

Для run-типов domain_id — новый доменный run_id, status_url — существующий GET единичного прогона. Для signal/index domain_id — версия паспорта/материал, status_url — GET consistency/материала. Под блокировкой parent, области допуска и версии проверить expected_revision, роль/сессию, неизменность входа и бюджет, зарегистрировать одну уникальную связь parent→child, доменную запись, намерение outbox и неизменяемое событие с actor, причиной, ключом и временем. Повтор после потери HTTP-ответа получает те же ID. Два разных ключа или два сотрудника одновременно — один 202; второй 409 retry_already_authorized с ID и status_url доступного потомка. Если изменилась только версия состояния без выданного разрешения — 409 operation_changed, прочитать статус заново. Если права отозваны — 403. Неверный/изменившийся вход не допускает оплату, причину показать сотруднику.

| Код HTTP | Контракт ошибки |
|---|---|
| 401 / 403 / 404 | Штатные unauthenticated, session_expired, user_disabled / forbidden, csrf_failed / not_found для отсутствующего или скрытого объекта по правилам доменного маршрута. Не возвращать ID чужих объектов в details. |
| 409 | payment_confirmation_required при обычном новом старте поверх unknown; operation_held, operation_changed, retry_already_authorized, retry_not_allowed, idempotency_conflict, intent_key_required; прежние persona_archived, content_changed, no_draft и прочие доменные коды сохраняются. При held нет кнопки платного повтора. |
| 422 | validation_error для неверного UUID заголовка, отсутствующего обязательного ключа на retry, expected_revision <1, отсутствующего true или причины длиной вне 1–500 после trim; прежние ошибки параметров остаются. |
| 503 | queue_paused при закрытом приёме новых фоновых операций, недоступная БД или штатная ошибка конфигурации модели. Обрыв после commit требует сверки по ключу. Отказ доставки в Redis после commit сохраняет 202 для run и прежний код других успешно принятых операций. |

Пример ошибки API:

```json
{"error":{"code":"payment_confirmation_required","message":"Исход предыдущего запроса неизвестен. Требуется явное решение.","details":{"operation_id":"44000000-0000-4000-8000-000000000001","revision":3},"request_id":"example-request-17"}}
```

### Диагностика и поведение web

Пример 200 GET /jobs/status. counts — разреженное отображение семи технических состояний, отсутствующее значение равно нулю. Возраст в секундах UTC, null при отсутствии наблюдения. mode — closed/open/draining. maintenance_at — последняя успешно завершённая служебная итерация.

```json
{"backend":"Celery + Redis","mode":"open","counts":{"queued":2,"running":1,"unknown":1},"oldest_queued_seconds":49,"stale_running":0,"maintenance_at":"2026-11-25T12:01:00Z"}
```

```json
{"name":"queue","title":"Фоновые задачи","status":"configured","verified":false,"ok":false,"error":"Служебный worker не ответил.","latency_ms":2000,"detail":{"backend":"Celery + Redis","long_workers":1,"service_workers":0,"maintenance_age_seconds":49},"how_to_connect":"Проверьте Redis, оба worker и расписание."}
```

При обычном чтении integrations/status verified=false до отдельной активной проверки. Для активной диагностики ok=true только при успешных ping Redis и обоих назначений и возрасте успешной служебной итерации ≤45 с; отсутствие значения — ещё не проверено. На этом маршруте не выполнять LLM check и не отправлять прикладной job. Ограничить время диагностики 6 с. Показывать сотруднику доступные роли/возможности, включая нули. Агрегаты без списка чужих работ, исходных текстов и ключей.

Web сохраняет прежние формы. Для queued — «В очереди» и прошедшее время, для running — «Выполняется», для retry — «Следующая попытка» с серверным временем. При длительном ожидании (от 60 с) дать обновить статус, без обещания срока завершения. Активную вкладку опрашивать GET каждые 3–10 с, при ошибке чтения сохранить последний ответ/ввод, при повторе делать GET. Для held/unknown/done/failed остановить периодический опрос, оставить ручное обновление. При неизвестной оплате показать server message и отдельное согласие только при can_authorize_retry; повторный клик блокируется и защищён сервером. Подтверждение не выводится для admin только по наличию audit.read/diagnose. Указание автора запроса, модели и судьбы результата берётся из серверных данных; для расписания показать системное происхождение. Перезагрузка, просмотр истории и проверка допуска не создают платных шагов.

## Бюджет мониторинга · RC2

GET /topics/{id}/monitoring и строки topics в GET /monitoring/overview возвращают month_spent_rub (подтверждённый подытог в рублях, до двух знаков) и month_spend_uncertain (есть несверенный расход). При true клиент показывает подытог и предупреждение вместе. Числовое поле сохраняет прежний тип. Оба значения вычисляются по одной сводке бюджета темы.
