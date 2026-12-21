"""Modelo ORM da tabela usuarios (apenas 3 perfis, sem CCOI)."""

from datetime import datetime, timezone
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, Index, String
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PerfilUsuario(StrEnum):
    """Perfis únicos do Geoportal do COPE."""

    SOLICITANTE = "SOLICITANTE"
    ENGENHEIRO_COPE = "ENGENHEIRO_COPE"
    ADMIN = "ADMIN"


class StatusConta(StrEnum):
    """Situação cadastral verificada fail-closed em toda requisição."""

    ATIVA = "ATIVA"
    INATIVA = "INATIVA"
    BLOQUEADA = "BLOQUEADA"


class EscopoDescobertaRestrita(StrEnum):
    """Comportamento de descoberta para cenas RESTRITA não autorizadas."""

    SILENCIOSO = "SILENCIOSO"
    DESCOBERTA_LIBERACAO = "DESCOBERTA_LIBERACAO"


class Usuario(Base):
    """Usuário do Geoportal do COPE."""

    __tablename__ = "usuarios"
    __table_args__ = (
        CheckConstraint(
            "perfil IN ('SOLICITANTE', 'ENGENHEIRO_COPE', 'ADMIN')",
            name="perfil_valido",
        ),
        CheckConstraint(
            "status_conta IN ('ATIVA', 'INATIVA', 'BLOQUEADA')",
            name="status_conta_valido",
        ),
        CheckConstraint(
            "escopo_descoberta_restrita IN ('SILENCIOSO', 'DESCOBERTA_LIBERACAO')",
            name="escopo_descoberta_valido",
        ),
        Index(
            "ix_usuarios_cenas_restritas_autorizadas_gin",
            "cenas_restritas_autorizadas_ids",
            postgresql_using="gin",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    nome: Mapped[str] = mapped_column(String(255), nullable=False)
    organizacao: Mapped[str] = mapped_column(String(255), nullable=False)
    perfil: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    status_conta: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=StatusConta.ATIVA.value,
        index=True,
    )
    escopo_descoberta_restrita: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=EscopoDescobertaRestrita.SILENCIOSO.value,
    )
    cenas_restritas_autorizadas_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)),
        nullable=False,
        default=list,
    )
    oidc_subject: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    ultimo_acesso_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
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
