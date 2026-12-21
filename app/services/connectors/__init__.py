"""Fábrica de conectores da Zona 3 guiada por OPERATIONAL_CONNECTOR_MODE."""

from app.core.config import Settings, get_settings
from app.services.connectors.base import SpaceSystemConnector
from app.services.connectors.mock import MockOperationalConnector


def get_space_connector(settings: Settings | None = None) -> SpaceSystemConnector:
    """Instancia o conector operacional configurado (apenas 'mock' na Etapa B1)."""
    cfg = settings or get_settings()
    if cfg.OPERATIONAL_CONNECTOR_MODE == "mock":
        return MockOperationalConnector(
            staging_bucket_padrao=cfg.S3_BUCKET_STAGING,
            staging_ttl_horas_padrao=cfg.STAGING_TTL_HOURS,
        )
    raise ValueError(
        f"Modo de conector operacional não suportado nesta etapa: {cfg.OPERATIONAL_CONNECTOR_MODE!r}"
    )


__all__ = ["MockOperationalConnector", "SpaceSystemConnector", "get_space_connector"]
