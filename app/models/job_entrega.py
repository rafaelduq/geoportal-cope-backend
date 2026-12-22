"""Modelo ORM da tabela jobs_entrega (Motor de Entregas Otimizadas e Staging TTL)."""

from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from geoalchemy2 import Geometry
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PerfilEntrega(StrEnum):
    """Perfil técnico do produto gerado para entrega ao usuário."""

    OPERACIONAL_COG_16BIT = "OPERACIONAL_COG_16BIT"
    TECNICO_COMPLETO_SLC = "TECNICO_COMPLETO_SLC"


class ModoEntrega(StrEnum):
    """Modalidade de empacotamento e disponibilização da entrega."""

    DOWNLOAD_COMPLETO = "DOWNLOAD_COMPLETO"
    CLIP_AND_SHIP = "CLIP_AND_SHIP"
    SFTP_ASSINCRONO = "SFTP_ASSINCRONO"


class StatusJobEntrega(StrEnum):
    """Ciclo de vida de um job de preparo e disponibilização em staging-deliveries."""

    ENFILEIRADO = "ENFILEIRADO"
    PROCESSANDO = "PROCESSANDO"
    PRONTO = "PRONTO"
    EXPIRADO = "EXPIRADO"
    FALHOU = "FALHOU"


class JobEntrega(Base):
    """Job persistido no PostgreSQL para preparo e download com TTL em staging."""

    __tablename__ = "jobs_entrega"
    __table_args__ = (
        CheckConstraint(
            "perfil_entrega IN ('OPERACIONAL_COG_16BIT', 'TECNICO_COMPLETO_SLC')",
            name="perfil_entrega_valido",
        ),
        CheckConstraint(
            "modo_entrega IN ('DOWNLOAD_COMPLETO', 'CLIP_AND_SHIP', 'SFTP_ASSINCRONO')",
            name="modo_entrega_valido",
        ),
        CheckConstraint(
            "status IN ('ENFILEIRADO', 'PROCESSANDO', 'PRONTO', 'EXPIRADO', 'FALHOU')",
            name="status_job_entrega_valido",
        ),
        CheckConstraint(
            "bbox_aoi_recorte IS NULL OR array_length(bbox_aoi_recorte, 1) = 4",
            name="bbox_aoi_recorte_4_coords",
        ),
        CheckConstraint(
            "economia_banda_pct >= 0 AND economia_banda_pct <= 100",
            name="economia_banda_pct_faixa",
        ),
        CheckConstraint(
            "sha256_pacote IS NULL OR char_length(sha256_pacote) = 64",
            name="sha256_pacote_64_chars",
        ),
        Index(
            "ix_jobs_entrega_pico_usuario",
            "solicitante_id",
            "criado_em",
        ),
        Index(
            "ix_jobs_entrega_status_expira",
            "status",
            "expira_em_utc",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    protocolo_entrega: Mapped[str] = mapped_column(
        String(48),
        unique=True,
        index=True,
        nullable=False,
    )
    solicitante_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("usuarios.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    cena_stac_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("cenas_stac.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    pedido_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("pedidos_imageamento.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    perfil_entrega: Mapped[str] = mapped_column(String(40), nullable=False)
    modo_entrega: Mapped[str] = mapped_column(String(32), nullable=False)
    polarizacoes_selecionadas: Mapped[list[str]] = mapped_column(
        ARRAY(String(16)),
        nullable=False,
        default=list,
    )
    geometria_aoi_recorte: Mapped[Any | None] = mapped_column(
        Geometry(geometry_type="POLYGON", srid=4326, spatial_index=True),
        nullable=True,
    )
    bbox_aoi_recorte: Mapped[list[float] | None] = mapped_column(
        ARRAY(Float),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=StatusJobEntrega.ENFILEIRADO.value,
        index=True,
    )
    tamanho_original_referencia_mb: Mapped[Decimal] = mapped_column(
        Numeric(10, 2),
        nullable=False,
    )
    tamanho_estimado_mb: Mapped[Decimal] = mapped_column(
        Numeric(10, 2),
        nullable=False,
    )
    economia_banda_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2),
        nullable=False,
    )
    staging_bucket: Mapped[str] = mapped_column(String(100), nullable=False)
    staging_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    content_type: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        default="image/tiff",
    )
    tamanho_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    expira_em_utc: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    sha256_pacote: Mapped[str | None] = mapped_column(String(64), nullable=True)
    marca_dagua_rastreio_id: Mapped[str] = mapped_column(
        String(96),
        unique=True,
        index=True,
        nullable=False,
    )
    # Uso estritamente interno para rastreio da Zona 3; jamais serializado ao usuário.
    referencia_bruta_zona3: Mapped[str | None] = mapped_column(String(512), nullable=True)
    destino_sftp_referencia: Mapped[str | None] = mapped_column(String(255), nullable=True)
    downloads_realizados: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mensagem_erro: Mapped[str | None] = mapped_column(Text, nullable=True)
    parametros_execucao: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
    )
    criado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    concluido_em: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    atualizado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
