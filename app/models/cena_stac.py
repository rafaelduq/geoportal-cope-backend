"""Modelo ORM da tabela cenas_stac com geometria PostGIS e envelope regional de 0,5°."""

from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from geoalchemy2 import Geometry
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Numeric,
    String,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.sistema_espacial import SistemaEspacial


class ClassificacaoCena(StrEnum):
    """Classificação de acesso das cenas COG armazenadas no Geoportal."""

    ABERTA = "ABERTA"
    RESTRITA = "RESTRITA"


class CenaStac(Base):
    """Metadados STAC e referência ao ativo leve COG (dado bruto permanece na Zona 3)."""

    __tablename__ = "cenas_stac"
    __table_args__ = (
        CheckConstraint(
            "classificacao IN ('ABERTA', 'RESTRITA')",
            name="classificacao_valida",
        ),
        CheckConstraint(
            "array_length(bbox, 1) = 4",
            name="bbox_4_coordenadas",
        ),
        CheckConstraint(
            "array_length(bbox_grade_05, 1) = 4",
            name="bbox_grade_05_4_coordenadas",
        ),
        CheckConstraint(
            "(classificacao = 'ABERTA' AND origem_restricao IS NULL) OR "
            "(classificacao = 'RESTRITA' AND origem_restricao IS NOT NULL)",
            name="origem_restricao_consistente",
        ),
        CheckConstraint(
            "char_length(file_checksum_sha256) = 64",
            name="checksum_sha256_64_chars",
        ),
        Index(
            "ix_cenas_stac_polarizacoes_gin",
            "polarizacoes_disponiveis",
            postgresql_using="gin",
        ),
        Index(
            "ix_cenas_stac_metadados_gin",
            "metadados_stac",
            postgresql_using="gin",
        ),
        Index(
            "ix_cenas_stac_classificacao_data",
            "classificacao",
            "data_aquisicao",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    stac_id: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    sistema_espacial_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sistemas_espaciais.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    data_aquisicao: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    geometria: Mapped[Any] = mapped_column(
        Geometry(geometry_type="POLYGON", srid=4326, spatial_index=True),
        nullable=False,
    )
    bbox: Mapped[list[float]] = mapped_column(ARRAY(Float), nullable=False)
    envelope_grade_05: Mapped[Any] = mapped_column(
        Geometry(geometry_type="POLYGON", srid=4326, spatial_index=True),
        nullable=False,
    )
    bbox_grade_05: Mapped[list[float]] = mapped_column(ARRAY(Float), nullable=False)
    classificacao: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    origem_restricao: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cog_bucket: Mapped[str] = mapped_column(String(100), nullable=False)
    cog_key: Mapped[str] = mapped_column(String(512), nullable=False)
    thumbnail_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    file_checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    polarizacoes_disponiveis: Mapped[list[str]] = mapped_column(
        ARRAY(String(16)),
        nullable=False,
        default=list,
    )
    tamanho_estimado_mb: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    metadados_stac: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
    )
    referencia_bruta_zona3: Mapped[str | None] = mapped_column(String(512), nullable=True)
    criado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    atualizado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    sistema_espacial: Mapped[SistemaEspacial] = relationship(lazy="joined")
