# Worker и beat

Рабочая точка входа — `celery -A app.celery_app` из образа API. В [Compose](../../docker-compose.prod.yml) используются очереди `lichnosti-long` и `lichnosti-service` и один экземпляр beat. PK операции доставляется через Redis. Lease, состояния, квитанции и результаты хранятся в PostgreSQL. Отдельный модуль `worker/celery_app.py` — прежний каркас.

[Гарантии E-040](../../docs/background-jobs.md) · [Эксплуатационная проверка](../../docs/deployment.md)
