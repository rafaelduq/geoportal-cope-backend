"""Configurações da aplicação carregadas exclusivamente via variáveis de ambiente."""

from functools import lru_cache
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configurações centralizadas e portáveis (Railway e servidores físicos)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Aplicação
    APP_NAME: str = "Geoportal do COPE - API"
    APP_ENV: str = "development"
    DEBUG: bool = False
    API_V1_PREFIX: str = "/api/v1"
    RUN_SEED_ON_STARTUP: bool = False

    # CORS (string separada por vírgulas para compatibilidade com .env e Railway)
    CORS_ORIGINS: str = "http://localhost:5173"

    # Banco de Dados (PostgreSQL + PostGIS)
    DATABASE_URL: str = "postgresql+asyncpg://cope:cope_dev_pass@localhost:5432/geoportal_cope"

    # Autenticação
    AUTH_MODE: Literal["DEV_AUTH_SWITCH", "OIDC"] = "DEV_AUTH_SWITCH"
    JWT_SECRET_KEY: str = "dev-apenas-definir-via-variavel-de-ambiente"
    JWT_EXPIRE_MINUTES: int = 60
    OIDC_ISSUER_URL: str = ""
    OIDC_CLIENT_ID: str = ""

    # Conector com Servidores Operacionais (Zona 3)
    OPERATIONAL_CONNECTOR_MODE: str = "mock"

    # Limites de Upload / Segurança
    MAX_GEO_UPLOAD_MB: int = 5

    # Storage S3-Compatível (buckets segregados)
    S3_STORAGE_MODE: Literal["s3", "mock"] = "mock"
    S3_REGION: str = "us-east-1"
    S3_ADDRESSING_STYLE: Literal["path", "virtual"] = "path"
    S3_PRESIGNED_TTL_SECONDS: int = 60
    S3_ENDPOINT_URL: str = "http://s3-storage:8333"
    S3_ACCESS_KEY: str = ""
    S3_SECRET_KEY: str = ""
    S3_BUCKET_QUARANTINE: str = "quarantine"
    S3_BUCKET_COG_ABERTA: str = "cog-aberta"
    S3_BUCKET_COG_RESTRITA: str = "cog-restrita"
    S3_BUCKET_STAGING: str = "staging-deliveries"
    STAGING_TTL_HOURS: int = 48

    # Overrides opcionais por papel (compatibilidade com Railway Storage Buckets)
    S3_QUARANTINE_ENDPOINT_URL: str = ""
    S3_QUARANTINE_ACCESS_KEY: str = ""
    S3_QUARANTINE_SECRET_KEY: str = ""
    S3_COG_ABERTA_ENDPOINT_URL: str = ""
    S3_COG_ABERTA_ACCESS_KEY: str = ""
    S3_COG_ABERTA_SECRET_KEY: str = ""
    S3_COG_RESTRITA_ENDPOINT_URL: str = ""
    S3_COG_RESTRITA_ACCESS_KEY: str = ""
    S3_COG_RESTRITA_SECRET_KEY: str = ""
    S3_STAGING_ENDPOINT_URL: str = ""
    S3_STAGING_ACCESS_KEY: str = ""
    S3_STAGING_SECRET_KEY: str = ""
    # Overrides adicionais por papel (vazio = fallback para as variáveis globais S3_*)
    S3_QUARANTINE_BUCKET_NAME: str = ""
    S3_QUARANTINE_REGION: str = ""
    S3_QUARANTINE_ADDRESSING_STYLE: Literal["", "path", "virtual"] = ""
    S3_COG_ABERTA_BUCKET_NAME: str = ""
    S3_COG_ABERTA_REGION: str = ""
    S3_COG_ABERTA_ADDRESSING_STYLE: Literal["", "path", "virtual"] = ""
    S3_COG_RESTRITA_BUCKET_NAME: str = ""
    S3_COG_RESTRITA_REGION: str = ""
    S3_COG_RESTRITA_ADDRESSING_STYLE: Literal["", "path", "virtual"] = ""
    S3_STAGING_BUCKET_NAME: str = ""
    S3_STAGING_REGION: str = ""
    S3_STAGING_ADDRESSING_STYLE: Literal["", "path", "virtual"] = ""

    # Pool SQLAlchemy Async (defaults enxutos para baixo consumo de RAM)
    DB_POOL_SIZE: int = 3
    DB_MAX_OVERFLOW: int = 2
    DB_POOL_RECYCLE: int = 300
    DB_POOL_PRE_PING: bool = True

    # Serviços auxiliares (Etapas B2/B4)
    REDIS_URL: str = "redis://localhost:6379/0"
    TITILER_MODE: Literal["proxy", "mock"] = "mock"
    TITILER_INTERNAL_URL: str = "http://tiler:8000"
    TITILER_TIMEOUT_SECONDS: float = 10.0

    # Motor de entregas, detecção de pico e higiene de contas (Etapa B4)
    DELIVERY_EXECUTOR_MODE: Literal["inline", "background", "celery"] = "inline"
    EXTRACTION_SPIKE_WINDOW_MINUTES: int = 10
    EXTRACTION_SPIKE_MAX_JOBS: int = 5
    ACCOUNT_INACTIVITY_DAYS_THRESHOLD: int = 90
    ADMIN_ACTIVE_ALERT_THRESHOLD: int = 2

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def normalizar_database_url(cls, valor: str) -> str:
        """Converte postgres:// e postgresql:// (padrão Railway) para postgresql+asyncpg://."""
        if not isinstance(valor, str):
            raise ValueError("DATABASE_URL deve ser uma string de conexão válida.")
        url = valor.strip()
        if url.startswith("postgres://"):
            return "postgresql+asyncpg://" + url[len("postgres://") :]
        if url.startswith("postgresql://"):
            return "postgresql+asyncpg://" + url[len("postgresql://") :]
        return url

    @field_validator("AUTH_MODE", mode="before")
    @classmethod
    def normalizar_auth_mode(cls, valor: str) -> str:
        if isinstance(valor, str):
            return valor.strip().upper()
        return valor

    @field_validator("OPERATIONAL_CONNECTOR_MODE", mode="before")
    @classmethod
    def normalizar_conector_mode(cls, valor: str) -> str:
        if isinstance(valor, str):
            return valor.strip().lower()
        return valor

    @field_validator(
        "S3_STORAGE_MODE",
        "S3_ADDRESSING_STYLE",
        "S3_QUARANTINE_ADDRESSING_STYLE",
        "S3_COG_ABERTA_ADDRESSING_STYLE",
        "S3_COG_RESTRITA_ADDRESSING_STYLE",
        "S3_STAGING_ADDRESSING_STYLE",
        "TITILER_MODE",
        "DELIVERY_EXECUTOR_MODE",
        mode="before",
    )
    @classmethod
    def normalizar_modos_minusculos(cls, valor: str) -> str:
        if isinstance(valor, str):
            return valor.strip().lower()
        return valor

    @model_validator(mode="after")
    def aplicar_nomes_bucket_por_papel(self) -> "Settings":
        """Propaga S3_<PAPEL>_BUCKET_NAME para S3_BUCKET_* (compatível com código e scripts legados)."""
        pares = {
            "S3_QUARANTINE_BUCKET_NAME": "S3_BUCKET_QUARANTINE",
            "S3_COG_ABERTA_BUCKET_NAME": "S3_BUCKET_COG_ABERTA",
            "S3_COG_RESTRITA_BUCKET_NAME": "S3_BUCKET_COG_RESTRITA",
            "S3_STAGING_BUCKET_NAME": "S3_BUCKET_STAGING",
        }
        for origem, destino in pares.items():
            valor = (getattr(self, origem) or "").strip()
            if valor:
                object.__setattr__(self, destino, valor)
        return self

    @model_validator(mode="after")
    def validar_travas_producao(self) -> "Settings":
        """Bloqueia boot em produção caso storage ou TiTiler estejam em modo mock."""
        if self.APP_ENV.strip().lower() in {"production", "prod"}:
            if self.S3_STORAGE_MODE != "s3":
                raise ValueError(
                    "Configuração insegura (fail-closed): S3_STORAGE_MODE deve ser 's3' em APP_ENV=production."
                )
            if self.TITILER_MODE != "proxy":
                raise ValueError(
                    "Configuração insegura (fail-closed): TITILER_MODE deve ser 'proxy' em APP_ENV=production."
                )
        return self

    @property
    def cors_origins_list(self) -> list[str]:
        """Retorna a lista higienizada de origens CORS permitidas."""
        return [origem.strip() for origem in self.CORS_ORIGINS.split(",") if origem.strip()]


@lru_cache
def get_settings() -> Settings:
    """Retorna instância cacheada das configurações."""
    return Settings()
