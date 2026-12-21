"""Modelo ORM da tabela pedidos_imageamento alinhado ao frontend e com mapeamento STAPI."""

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from geoalchemy2 import Geometry
from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ModalidadePedido(StrEnum):
    """Modalidades de atendimento previstas no Geoportal do COPE."""

    NOVA_COLETA = "NOVA_COLETA"
    ATENDIMENTO_ACERVO = "ATENDIMENTO_ACERVO"
    LIBERACAO_ACESSO = "LIBERACAO_ACESSO"


class StatusPedido(StrEnum):
    """Status internos consolidados no frontend do Geoportal do COPE."""

    SOLICITADO = "SOLICITADO"
    TRIAGEM = "TRIAGEM"
    AGUARDANDO_LIBERACAO = "AGUARDANDO_LIBERACAO"
    APROVADO = "APROVADO"
    EM_COLETA = "EM_COLETA"
    ENTREGUE = "ENTREGUE"
    REJEITADO = "REJEITADO"


class PrioridadePedido(StrEnum):
    """Prioridades operacionais para triagem na Fila do Engenheiro COPE."""

    BAIXA = "BAIXA"
    MEDIA = "MEDIA"
    ALTA = "ALTA"
    CRITICA = "CRITICA"


MAPA_STATUS_PARA_STAPI: dict[StatusPedido, str] = {
    StatusPedido.SOLICITADO: "received",
    StatusPedido.TRIAGEM: "pending",
    StatusPedido.AGUARDANDO_LIBERACAO: "pending_approval",
    StatusPedido.APROVADO: "accepted",
    StatusPedido.EM_COLETA: "processing",
    StatusPedido.ENTREGUE: "completed",
    StatusPedido.REJEITADO: "rejected",
}

MAPA_STAPI_PARA_STATUS: dict[str, StatusPedido] = {
    valor_stapi: status for status, valor_stapi in MAPA_STATUS_PARA_STAPI.items()
}


def mapear_status_para_stapi(status: StatusPedido | str) -> str:
    """Converte o status interno do frontend para o equivalente STAPI."""
    chave = StatusPedido(status) if isinstance(status, str) else status
    return MAPA_STATUS_PARA_STAPI[chave]


def mapear_stapi_para_status_interno(status_stapi: str) -> StatusPedido:
    """Converte status retornado por conector STAPI para o enum interno do frontend."""
    normalizado = status_stapi.strip().lower()
    if normalizado not in MAPA_STAPI_PARA_STATUS:
        raise ValueError(f"Status STAPI desconhecido ou não mapeado: {status_stapi!r}")
    return MAPA_STAPI_PARA_STATUS[normalizado]


class PedidoImageamento(Base):
    """Solicitação de nova coleta, atendimento de acervo ou liberação de acesso."""

    __tablename__ = "pedidos_imageamento"
    __table_args__ = (
        CheckConstraint(
            "modalidade IN ('NOVA_COLETA', 'ATENDIMENTO_ACERVO', 'LIBERACAO_ACESSO')",
            name="modalidade_valida",
        ),
        CheckConstraint(
            "status IN ('SOLICITADO', 'TRIAGEM', 'AGUARDANDO_LIBERACAO', "
            "'APROVADO', 'EM_COLETA', 'ENTREGUE', 'REJEITADO')",
            name="status_pedido_valido",
        ),
        CheckConstraint(
            "prioridade IN ('BAIXA', 'MEDIA', 'ALTA', 'CRITICA')",
            name="prioridade_pedido_valida",
        ),
        CheckConstraint(
            "bbox_aoi IS NULL OR array_length(bbox_aoi, 1) = 4",
            name="bbox_aoi_4_coordenadas",
        ),
        Index(
            "ix_pedidos_imageamento_fila_cope",
            "status",
            "prioridade",
            "criado_em",
        ),
        Index(
            "ix_pedidos_imageamento_concorrencia",
            "sistema_espacial_id",
            "status",
            "janela_inicio",
            "janela_fim",
        ),
        Index(
            "ix_pedidos_imageamento_cobertura_oculta",
            "possui_cobertura_acervo_oculta",
            "status",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    protocolo: Mapped[str] = mapped_column(String(40), unique=True, index=True, nullable=False)
    solicitante_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("usuarios.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    engenheiro_responsavel_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("usuarios.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    sistema_espacial_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sistemas_espaciais.id", ondelete="RESTRICT"),
        nullable=True,
    )
    cena_stac_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("cenas_stac.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    modalidade: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=StatusPedido.SOLICITADO.value,
        index=True,
    )
    status_stapi: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=MAPA_STATUS_PARA_STAPI[StatusPedido.SOLICITADO],
        index=True,
    )
    prioridade: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=PrioridadePedido.MEDIA.value,
        index=True,
    )
    finalidade: Mapped[str | None] = mapped_column(String(120), nullable=True)
    orgao_demandante: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default="Não informado",
    )
    geometria_aoi: Mapped[Any | None] = mapped_column(
        Geometry(geometry_type="POLYGON", srid=4326, spatial_index=True),
        nullable=True,
    )
    bbox_aoi: Mapped[list[float] | None] = mapped_column(ARRAY(Float), nullable=True)
    janela_inicio: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    janela_fim: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    justificativa: Mapped[str] = mapped_column(Text, nullable=False)
    motivo_rejeicao: Mapped[str | None] = mapped_column(Text, nullable=True)
    parametros_solicitados: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
    )
    # Campo exclusivamente interno ao ENGENHEIRO_COPE (nunca exposto ao SOLICITANTE).
    possui_cobertura_acervo_oculta: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )
    ordem_externa_zona3_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    historico: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
    )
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
