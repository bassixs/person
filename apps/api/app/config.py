"""Конфигурация приложения. Все секреты — только из окружения, никогда не уходят на frontend."""

import os
from decimal import Decimal
from functools import lru_cache
from uuid import UUID

from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class VerifiedTariffSettings(BaseModel):
    # The operator installs entries only after verifying the provider's tariff evidence.
    provider: str = Field(min_length=1, max_length=128)
    endpoint: str = Field(min_length=1, max_length=200)
    model: str = Field(min_length=1, max_length=200)
    version: str = Field(pattern=r"^[a-zA-Z0-9._:/-]{1,128}$")
    evidence_ref: str = Field(min_length=1, max_length=500)
    max_input_tokens: int = Field(ge=0, le=2**31 - 1, strict=True)
    max_output_tokens: int = Field(ge=0, le=2**31 - 1, strict=True)
    input_rub_per_million: Decimal = Field(ge=0, lt=10**13)
    output_rub_per_million: Decimal = Field(ge=0, lt=10**13)
    fixed_rub: Decimal = Field(ge=0, lt=10**13)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../../.env"), extra="ignore", env_ignore_empty=True
    )

    app_env: str = Field(default="development", description="development | test | production")
    database_url: str = "postgresql+psycopg://lichnosti:lichnosti@localhost:5432/lichnosti"

    # Сессии
    session_ttl_hours: int = 12
    session_cookie_name: str = "lichnosti_session"
    csrf_cookie_name: str = "lichnosti_csrf"
    cookie_secure: bool = False  # в production обязательно true (HTTPS)

    # Ограничение попыток входа (на процесс API)
    login_max_attempts: int = 8
    login_window_seconds: int = 300

    cors_origins: list[str] = ["http://localhost:5173"]

    # LLM: OpenAI-compatible адаптер. Без ключа — честный статус «не подключено».
    llm_base_url: str | None = None
    llm_api_key: SecretStr | None = None
    llm_model: str | None = None  # интервью, предложения, углубление (E-028)
    # Модели по ролям (E-028); пусто — используется llm_model
    llm_model_check: str | None = None  # «Проверить целостность», объяснения лаборатории
    llm_model_final: str | None = None  # финальная проверка перед активацией
    # Decisions API (быстрые вероятностные ответы без текста): «светофор», судейство лаборатории
    decisions_model: str | None = None
    # Эмбеддинги для смыслового поиска (E-037): тот же провайдер, что и LLM; пусто — только
    # полнотекстовый поиск с честным статусом.
    embedding_model: str | None = None
    embedding_dimensions: int = 1024
    # Ниже этого сходства смысловое совпадение не показываем (замер: нерелевантное 0.11–0.14)
    semantic_min_similarity: float = 0.2
    llm_timeout_seconds: float = 60.0
    # response_format=json_object; выключите, если провайдер его не поддерживает
    llm_json_mode: bool = True
    # Потолок длины ответа: без него JSON может оборваться;
    # AITUNNEL резервирует оплату именно по нему.
    llm_max_tokens: int = 8000
    ai_monthly_budget_rub: Decimal | None = Field(default=None, ge=0, lt=10**13)
    ai_verified_tariffs: list[VerifiedTariffSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_tariff_identity(self):
        identities = {(t.provider, t.endpoint, t.model) for t in self.ai_verified_tariffs}
        if len(identities) != len(self.ai_verified_tariffs):
            raise ValueError("Duplicate verified tariff for the same provider, endpoint and model")
        return self

    # Веб-поиск (провайдер не выбран владельцем — только конфигурация)
    search_provider: str | None = None
    search_api_key: SecretStr | None = None

    # MAX
    max_bot_token: SecretStr | None = None
    max_api_base_url: str = "https://platform-api2.max.ru"

    # External dispatch remains disabled after restoring a database, even if its epoch was open.
    queue_execution_enabled: bool = False
    queue_runtime_epoch: UUID | None = None
    queue_max_attempts: int = Field(default=3, ge=1, le=10)
    queue_heartbeat_seconds: int = Field(default=10, ge=1, le=60)
    queue_lease_seconds: int = Field(default=60, ge=5, le=600)
    queue_retry_delay_seconds: int = Field(default=15, ge=1, le=300)
    queue_redispatch_seconds: int = Field(default=60, ge=5, le=600)

    redis_url: str = "redis://localhost:6379/0"


def model_for(role: str) -> str | None:
    """Модель для роли: interview | check | final. Неуказанная роль падает на основную модель."""
    s = get_settings()
    if role == "final":
        return (s.llm_model_final or "").strip() or None
    return (s.llm_model_check if role == "check" else None) or s.llm_model


@lru_cache
def get_settings() -> Settings:
    # Тесты не должны зависеть от локального .env (там может лежать настоящий ключ LLM).
    if os.environ.get("APP_ENV") == "test":
        return Settings(_env_file=None)  # type: ignore[call-arg]
    return Settings()
