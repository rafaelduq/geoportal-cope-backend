"""Modelo ORM da tabela sistemas_espaciais (cadastro dinâmico sem enums fixos)."""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Boolean, DateTime, Numeric, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class SistemaEspacial(Base):
    """Catálogo dinâmico de sistemas espaciais/constelações integrados ao COPE."""

    __tablename__ = "sistemas_espaciais"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    codigo: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    nome: Mapped[str] = mapped_column(String(150), nullable=False)
    tipo_sensor: Mapped[str] = mapped_column(String(50), index=True, nullable=False)
    operador: Mapped[str] = mapped_column(String(150), nullable=False)
    polarizacoes_bandas_suportadas: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
    )
    resolucao_espacial_m: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    suporta_nova_coleta: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    conector_chave: Mapped[str] = mapped_column(String(64), nullable=False, default="mock")
    parametros_conector: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
    )
    ativo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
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
