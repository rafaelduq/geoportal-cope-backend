"""Schemas segregados de pedidos_imageamento alinhados aos 7 status do frontend."""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.pedido_imageamento import (
    ModalidadePedido,
    StatusPedido,
    mapear_status_para_stapi,
)


class HistoricoPedidoItem(BaseModel):
    """Evento imutável registrado no histórico do pedido."""

    model_config = ConfigDict(extra="forbid")

    status_anterior: StatusPedido | None = None
    status_novo: StatusPedido
    status_stapi: str
    em_utc: datetime
    ator_id: UUID
    observacao: str = ""
    visivel_solicitante: bool = True


class PedidoImageamentoSolicitanteOut(BaseModel):
    """Visão do SOLICITANTE — omite possui_cobertura_acervo_oculta e referências internas."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    protocolo: str
    solicitante_id: UUID
    sistema_espacial_id: UUID | None = None
    cena_stac_id: UUID | None = None
    modalidade: ModalidadePedido
    status: StatusPedido
    status_stapi: str
    janela_inicio: datetime | None = None
    janela_fim: datetime | None = None
    justificativa: str
    parametros_solicitados: dict[str, Any] = Field(default_factory=dict)
    historico: list[HistoricoPedidoItem] = Field(default_factory=list)
    criado_em: datetime
    atualizado_em: datetime

    @classmethod
    def de_modelo(cls, pedido: Any) -> "PedidoImageamentoSolicitanteOut":
        historico_filtrado = [
            HistoricoPedidoItem.model_validate(item)
            for item in (pedido.historico or [])
            if item.get("visivel_solicitante", True)
        ]
        status_enum = StatusPedido(pedido.status)
        return cls(
            id=pedido.id,
            protocolo=pedido.protocolo,
            solicitante_id=pedido.solicitante_id,
            sistema_espacial_id=pedido.sistema_espacial_id,
            cena_stac_id=pedido.cena_stac_id,
            modalidade=ModalidadePedido(pedido.modalidade),
            status=status_enum,
            status_stapi=pedido.status_stapi or mapear_status_para_stapi(status_enum),
            janela_inicio=pedido.janela_inicio,
            janela_fim=pedido.janela_fim,
            justificativa=pedido.justificativa,
            parametros_solicitados=pedido.parametros_solicitados or {},
            historico=historico_filtrado,
            criado_em=pedido.criado_em,
            atualizado_em=pedido.atualizado_em,
        )


class PedidoImageamentoEngenheiroOut(BaseModel):
    """Visão operacional do ENGENHEIRO_COPE — inclui triagem de acervo oculto."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    protocolo: str
    solicitante_id: UUID
    engenheiro_responsavel_id: UUID | None = None
    sistema_espacial_id: UUID | None = None
    cena_stac_id: UUID | None = None
    modalidade: ModalidadePedido
    status: StatusPedido
    status_stapi: str
    janela_inicio: datetime | None = None
    janela_fim: datetime | None = None
    justificativa: str
    parametros_solicitados: dict[str, Any] = Field(default_factory=dict)
    possui_cobertura_acervo_oculta: bool
    ordem_externa_zona3_id: str | None = None
    historico: list[HistoricoPedidoItem] = Field(default_factory=list)
    criado_em: datetime
    atualizado_em: datetime

    @classmethod
    def de_modelo(cls, pedido: Any) -> "PedidoImageamentoEngenheiroOut":
        historico_completo = [
            HistoricoPedidoItem.model_validate(item) for item in (pedido.historico or [])
        ]
        status_enum = StatusPedido(pedido.status)
        return cls(
            id=pedido.id,
            protocolo=pedido.protocolo,
            solicitante_id=pedido.solicitante_id,
            engenheiro_responsavel_id=pedido.engenheiro_responsavel_id,
            sistema_espacial_id=pedido.sistema_espacial_id,
            cena_stac_id=pedido.cena_stac_id,
            modalidade=ModalidadePedido(pedido.modalidade),
            status=status_enum,
            status_stapi=pedido.status_stapi or mapear_status_para_stapi(status_enum),
            janela_inicio=pedido.janela_inicio,
            janela_fim=pedido.janela_fim,
            justificativa=pedido.justificativa,
            parametros_solicitados=pedido.parametros_solicitados or {},
            possui_cobertura_acervo_oculta=bool(pedido.possui_cobertura_acervo_oculta),
            ordem_externa_zona3_id=pedido.ordem_externa_zona3_id,
            historico=historico_completo,
            criado_em=pedido.criado_em,
            atualizado_em=pedido.atualizado_em,
        )
