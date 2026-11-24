"""Версии правил допуска. Меняются при несовместимом изменении проверки или оценки."""

from urllib.parse import urlsplit

from app.config import get_settings

VALIDATION_RULES_VERSION = "1"
LAB_SCORING_VERSION = "1"


def provider_id() -> str | None:
    # Для аудита нужен поставщик, без пути, параметров запроса и реквизитов.
    return urlsplit(get_settings().llm_base_url or "").hostname
