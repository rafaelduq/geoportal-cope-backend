"""Modelos ORM de auditoria append-only e alertas de segurança (ETIR)."""

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class DecisaoAuditoria(StrEnum):
    """Resultado de autorização registrado em logs_auditoria."""

    PERMITIDO = "PERMITIDO"
    NEGADO = "NEGADO"


class SeveridadeAlerta(StrEnum):
    """Classificação de severidade compatível com incidentes ETIR."""

    BAIXA = "BAIXA"
    MEDIA = "MEDIA"
    ALTA = "ALTA"
    CRITICA = "CRITICA"


class StatusAlerta(StrEnum):
    """Ciclo de vida de um alerta de segurança."""

    ABERTO = "ABERTO"
    EM_ANALISE = "EM_ANALISE"
    EXPORTADO_ETIR = "EXPORTADO_ETIR"
    ENCERRADO = "ENCERRADO"


class LogAuditoria(Base):
    """Registro imutável (append-only via trigger PostgreSQL) de ações e acessos."""

    __tablename__ = "logs_auditoria"
    __table_args__ = (
        CheckConstraint(
            "decisao IN ('PERMITIDO', 'NEGADO')",
            name="decisao_valida",
        ),
        CheckConstraint(
            "char_length(hash_evento_sha256) = 64",
            name="hash_evento_64_chars",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    ocorrido_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )
    correlation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    usuario_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("usuarios.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    perfil_snapshot: Mapped[str] = mapped_column(String(32), nullable=False)
    status_conta_snapshot: Mapped[str] = mapped_column(String(32), nullable=False)
    ip_origem: Mapped[str] = mapped_column(String(64), nullable=False, default="desconhecido")
    user_agent: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    acao: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    recurso_tipo: Mapped[str] = mapped_column(String(64), nullable=False)
    recurso_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    classificacao_recurso: Mapped[str | None] = mapped_column(String(32), nullable=True)
    decisao: Mapped[str] = mapped_column(String(16), nullable=False)
    motivo_codigo: Mapped[str | None] = mapped_column(String(100), nullable=True)
    detalhes: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    hash_evento_sha256: Mapped[str] = mapped_column(String(64), nullable=False)


class AlertaSeguranca(Base):
    """Alerta estruturado para geração de PacoteIncidenteETIR."""

    __tablename__ = "alertas_seguranca"
    __table_args__ = (
        CheckConstraint(
            "severidade IN ('BAIXA', 'MEDIA', 'ALTA', 'CRITICA')",
            name="severidade_valida",
        ),
        CheckConstraint(
            "status IN ('ABERTO', 'EM_ANALISE', 'EXPORTADO_ETIR', 'ENCERRADO')",
            name="status_alerta_valido",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    codigo_incidente: Mapped[str] = mapped_column(String(50), unique=True, index=True, nullable=False)
    criado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )
    severidade: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    categoria_etir: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=StatusAlerta.ABERTO.value,
        index=True,
    )
    usuario_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("usuarios.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    ip_origem: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resumo_ptbr: Mapped[str] = mapped_column(Text, nullable=False)
    logs_relacionados_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)),
        nullable=False,
        default=list,
    )
    evidencias: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
