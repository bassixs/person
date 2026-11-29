# «Личности»

Локальный [кандидат E-040 RC2](docs/E040-RC2.md) включает очередь аналитических операций на PostgreSQL, Redis и Celery. Исправление бюджета мониторинга проверено. Кандидат ожидает независимых и эксплуатационных испытаний. Последний принятый production по ENG-006 использует схему 0009.


Внутренняя платформа: версионируемые **вымышленные аналитические персоны**, Контекстный центр (темы, знания,
источники, мониторинг), ИИ-навыки и рабочий MAX-бот на общем backend.

> Персоны — внутренние модели для поиска вопросов и различий восприятия. Не реальные люди, не аккаунты
> соцсетей, не источник фактов. Публичные ответы — только с прозрачным авторством.

Продуктовый контекст: [`docs/PROJECT_CONTEXT.md`](docs/PROJECT_CONTEXT.md) · ТЗ: [`LICHNOSTI_Claude_Code_TZ.md`](LICHNOSTI_Claude_Code_TZ.md) ·
решения реализации: [`docs/DECISIONS.md`](docs/DECISIONS.md) · правила разработки: [`CLAUDE.md`](CLAUDE.md).

**Общий план, выполненные этапы и проверка владельцем:** [`docs/ROADMAP.md`](docs/ROADMAP.md).

**Рабочая система:** https://82-97-249-112.sslip.io — боевой сервер с HTTPS, PostgreSQL и ИИ (см. `docs/deployment.md`, E-031).

**Демо-версия (только интерфейс):** https://bassixs.github.io/person/ — данные хранятся лишь в вашем браузере,
сервера и общей базы нет. Это витрина интерфейса, а не рабочая система (см. `docs/DECISIONS.md`, E-017).

**Отчёт о проекте для руководства:** https://bassixs.github.io/person/about — персонажи (веер карточек и экран
персонажа на реальных данных легенд), как работает система, итоги этапа 1, план и что нужно для запуска (E-020).

## Состояние: итерации 1–3 реализованы, итерация 4 — в работе

| Что | Статус |
|---|---|
| Монорепо, миграции Alembic, PostgreSQL + JSONB | ✅ работает, проверено на PostgreSQL 16 |
| Вход (Argon2, HttpOnly cookie-сессии, CSRF, rate limit), роли admin/editor/author/operator, RBAC на backend | ✅ + тесты |
| Аудит действий (create/edit/archive/activate-попытки/вход) | ✅ |
| Каталог личностей: поиск, фильтры, сортировка, карточки/таблица, архив, создание вручную и из легенды | ✅ |
| Рабочая карточка: 3 колонки, 9 разделов гибридного паспорта (value + source_kind + certainty + подтверждение + связи + нарратив), сохранение с optimistic locking, content_hash, журнал | ✅ |
| Неизменяемость активной версии и исходной легенды — триггеры БД + API | ✅ + тесты |
| Барьер активации на сервере | ✅ блокирует (проверки/лаборатория — итерация 2) |
| Seed семи легенд **только как черновики** | ✅ `scripts/seed_personas.py --confirm` |
| Дизайн-система (светлая «бумага», как в отчёте `/about`, E-021), верхняя навигация, портреты персонажей, reduced motion | ✅ |
| Docker Compose (web/api/postgres/redis/worker), CI | ⚠️ написаны, **локально не запускались** (на машине разработки нет Docker) |
| LLM / веб-поиск / MAX | 🔌 адаптеры конфигурации и проверки соединения; без ключей — честно «не подключено» |
| **Итерация 2:** ИИ-интервью раундами по 3–5 вопросов, очередь предложений «было / станет» (принять / изменить / отклонить), «Предложить углубление», устаревание предложений, трасса вызовов ИИ (`ai_runs`) | ✅ backend + UI + тесты; с реальной моделью — после подключения LLM-ключа |
| **Подсказки пустого поля** — до трёх вариантов при фокусе, исходная легенда + текущий паспорт, объяснения и проверенные цитаты, явный выбор редактора | ✅ backend + UI + тесты + E2E; проверено с реальной моделью; E-039 |
| **Проверка целостности** (Luna Pro по кнопке, финальная Sonnet для активации), «светофор» Decisions, исправления → предложения, барьер активации по `content_hash` | ✅ backend + UI + тесты; проверено с настоящими моделями AITUNNEL |
| **Лаборатория** (6 групп, 12 тестов), отправка на согласование, **настоящая активация** v1.0 → черновик v1.1, экстренная приостановка | ✅ backend + UI + тесты; полный путь пройден с настоящими моделями |
| **Итерация 3: темы** — досье (суть, предыстория, участники, вопросы жителей, FAQ, неизвестное, противоречия), утверждения с источниками и сроками, версии, согласование и утверждение редактором, срочные пометки «не использовать как подтверждённое» | ✅ backend + UI + тесты |
| **База знаний и источники** — загрузка TXT/MD/CSV/PDF/DOCX/XLSX/изображений и ссылок (защита от SSRF), честные статусы извлечения, связь с темами, полнотекстовый поиск с цитатой, реестр источников с проверкой соединения и журналом | ✅ backend + UI + тесты |
| **Смысловой поиск** (итерация 4): эмбеддинги `pplx-embed-v1-4b` по замеру 10 моделей, pgvector, гибрид со словарным поиском, отбор кусков для карточки понимания | ✅ backend + UI + тесты; проверено с настоящей моделью |
| **Карточка понимания ИИ** — суть, известные факты с цитатами (сверяются с материалами сервером), непроверенное, противоречия, вопросы, пробелы; перенос пунктов в черновик по решению редактора | ✅ backend + UI + тесты; проверено с настоящей моделью |
| **Мониторинг избранных тем** — расписание, страницы/RSS/Atom, сравнение с досье, очередь редактора, спорные факты, уведомления и бюджет | ✅ backend + UI + тесты; внешние источники и LLM в тестах подменяются; реальный веб-поиск ещё не подключён |
| Управляемый реестр ИИ-навыков | Продолжение итерации 4 |
| Очередь аналитических операций | Локальный RC1, ожидает исправления бюджета и независимой приёмки |
| Задания и MAX-сценарии | ⏳ итерация 5 |

## Быстрый старт — Docker Compose

```bash
cp .env.example .env
docker compose up --build
```

Web: http://localhost:8080 · API: http://localhost:8000/api/v1/docs · health: `/api/v1/health`, ready: `/api/v1/ready`.

Создать первого пользователя (пароль спросит интерактивно):

```bash
docker compose exec api python -m app.cli create-user --email editor@example.org --name "Редактор" --roles editor
```

Импортировать семь исходных легенд как черновики (не активируются):

```bash
docker compose exec api python -m app.cli seed-personas --as editor@example.org --confirm
```

## Локальная разработка без Docker (Windows/macOS/Linux)

Требуется Python 3.12 и Node 22.

```bash
cd apps/api
python -m venv .venv
.venv/Scripts/pip install -r requirements-dev.txt pgserver   # Linux/macOS: .venv/bin/pip
```

Встроенный PostgreSQL 16 (пакет `pgserver`) — создаёт базы `lichnosti` и `lichnosti_test`, печатает URL:

```bash
apps/api/.venv/Scripts/python scripts/dev_postgres.py
```

Запишите `DATABASE_URL=…/lichnosti` в корневой `.env`, затем:

```bash
cd apps/api && .venv/Scripts/alembic upgrade head
```

```bash
cd apps/api && .venv/Scripts/python -m app.cli create-user --email editor@lichnosti.test --name "Редактор" --roles editor
```

```bash
apps/api/.venv/Scripts/python -m uvicorn app.main:app --app-dir apps/api --port 8000
```

```bash
cd apps/web && npm install && npm run dev
```

Откройте http://localhost:5173 (Vite проксирует `/api` на :8000).

## Проверки

```bash
cd apps/api && TEST_DATABASE_URL=postgresql+psycopg://…/lichnosti_test .venv/Scripts/python -m pytest
```

```bash
cd apps/api && .venv/Scripts/ruff check . && .venv/Scripts/mypy app && .venv/Scripts/alembic check
```

```bash
cd apps/web && npm run lint && npm run typecheck && npm test && npm run build
```

E2E (нужен запущенный стек и учётка редактора; `PW_CHANNEL=msedge|chrome` — установленный браузер):

```bash
cd apps/web && E2E_EMAIL=… E2E_PASSWORD=… PW_CHANNEL=msedge npx playwright test
```

## Структура

```
apps/api       FastAPI + SQLAlchemy + Alembic (доменная логика, RBAC, адаптеры LLM/поиска/MAX)
apps/web       React + Vite + TypeScript + Tailwind + TanStack Query
apps/worker    Celery-воркер (каркас)
apps/max-bot   описание MAX-интеграции (итерация 5)
infra/docker   Dockerfile'ы и nginx
scripts        dev_postgres.py, seed_personas.py
docs           контекст, решения, архитектура, API, модель данных, UI/UX, деплой
```
