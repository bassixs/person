# Архитектура

Модульный монолит. Web на React/Vite обращается к FastAPI. PostgreSQL 16 хранит доменные данные, версии и состояние операций. pgvector обслуживает смысловой поиск. Redis доставляет сообщения Celery, PostgreSQL остаётся источником истины для операций. На VPS Caddy обслуживает HTTPS и Web, API, БД и Redis работают в Compose. [Поставка](deployment.md) · [Очередь](background-jobs.md)

| Участок | Где смотреть |
| --- | --- |
| HTTP и права | [routers](../apps/api/app/routers), [RBAC](../apps/api/app/rbac.py), [сессии и CSRF](../apps/api/app/deps.py) |
| Домен и транзакции | [services](../apps/api/app/services), [models](../apps/api/app/models.py), [миграции](../apps/api/alembic/versions) |
| Версии и активация | [passport](../apps/api/app/passport.py), [активация](../apps/api/app/activation.py), [профили](../apps/api/app/services/profiles.py) |
| ИИ и реестр | [ai](../apps/api/app/ai), [сервис навыков](../apps/api/app/services/skills.py) |
| Приём материала и R5 | [tasks](../apps/api/app/routers/tasks.py), [контракт ядра](R5-API.md) |
| Фоновые процессы | [Celery](../apps/api/app/celery_app.py), [jobs](../apps/api/app/jobs.py), [queue_store](../apps/api/app/queue_store.py) |
| Web | [маршруты](../apps/web/src/router.tsx), [компоненты](../apps/web/src/components) |
| MAX | [диагностика](../apps/api/app/integrations/max.py). Рабочий бот ещё не реализован |

Паспорт, тематические утверждения, знания, параметры навыков и вход задания хранятся отдельно. Снимки фиксируют версии и источники, подтверждённые записи проверяются перед выдачей. Новая концепция сохраняет структуру монолита. Проектирование расширяемых паспортов, композиции навыков и перехода прав требует отдельного согласования.
