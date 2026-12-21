"""Schemas operacionais da Fila do Engenheiro COPE, STAPI e Ingestão Catalogada."""

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.exceptions import RequisicaoInvalidaError
from app.models.cena_stac import ClassificacaoCena
from app.models.pedido_imageamento import PrioridadePedido, StatusPedido
from app.schemas.cena_stac import CenaCompletaOut
from app.schemas.pedido_imageamento import PedidoImageamentoEngenheiroOut
from app.services.geo_sanitizer import sanitizar_objeto_geojson, validar_texto_livre_seguro


class OrdenacaoFilaCope(StrEnum):
    """Critérios de ordenação disponíveis para a Fila do Engenheiro COPE."""

    PRIORIDADE_E_DATA = "prioridade_e_data"
    CRIADO_EM_DESC = "criado_em_desc"
    ATUALIZADO_EM_DESC = "atualizado_em_desc"


class DemandaConcorrenteResumoOut(BaseModel):
    """Resumo de outro pedido aberto concorrente em espaço, tempo e sensor."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    protocolo: str
    status: StatusPedido
    prioridade: PrioridadePedido
    orgao_demandante: str
    sistema_espacial_id: UUID | None = None
    janela_inicio: datetime | None = None
    janela_fim: datetime | None = None


class ItemFilaCopeOut(PedidoImageamentoEngenheiroOut):
    """Item da fila do COPE enriquecido com sinalização de demandas concorrentes."""

    possui_demanda_concorrente: bool = False
    pedidos_concorrentes: list[DemandaConcorrenteResumoOut] = Field(default_factory=list)

    @classmethod
    def de_modelo_com_concorrencia(
        cls,
        pedido: Any,
        concorrentes: list[DemandaConcorrenteResumoOut] | None = None,
    ) -> "ItemFilaCopeOut":
        base = PedidoImageamentoEngenheiroOut.de_modelo(pedido)
        lista = list(concorrentes or [])
        return cls(
            **base.model_dump(),
            possui_demanda_concorrente=bool(lista),
            pedidos_concorrentes=lista,
        )


class ListaFilaCopePaginadaOut(BaseModel):
    """Envelope paginado de GET /api/v1/fila-cope."""

    model_config = ConfigDict(extra="forbid")

    total: int
    limit: int
    offset: int
    itens: list[ItemFilaCopeOut]


class RepriorizarPedidoIn(BaseModel):
    """Payload de repriorização na fila com justificativa obrigatória."""

    model_config = ConfigDict(extra="forbid")

    prioridade: PrioridadePedido
    justificativa: str = Field(..., max_length=2000)
    visivel_solicitante: bool = False

    @field_validator("justificativa")
    @classmethod
    def validar_justificativa(cls, valor: str) -> str:
        limpo = validar_texto_livre_seguro(valor, nome_campo="justificativa")
        if len(limpo) < 10:
            raise RequisicaoInvalidaError(
                "Justificativa obrigatória (mínimo de 10 caracteres) para repriorizar o pedido."
            )
        return limpo


class AtenderAcervoIn(BaseModel):
    """Payload para atender pedido vinculando cena existente no acervo STAC."""

    model_config = ConfigDict(extra="forbid")

    cena_stac_id: UUID
    observacao: str = Field(
        default="Demanda atendida com cena disponível no acervo STAC do COPE.",
        max_length=2000,
    )

    @field_validator("observacao")
    @classmethod
    def validar_observacao(cls, valor: str) -> str:
        limpo = validar_texto_livre_seguro(valor, nome_campo="observacao")
        if len(limpo) < 5:
            raise RequisicaoInvalidaError(
                "Observação deve conter pelo menos 5 caracteres úteis."
            )
        return limpo


class AprovarLiberacaoIn(BaseModel):
    """Payload para aprovação formal de pedido LIBERACAO_ACESSO."""

    model_config = ConfigDict(extra="forbid")

    observacao: str = Field(
        default="Liberação nominal de acesso aprovada pelo Engenheiro COPE.",
        max_length=2000,
    )

    @field_validator("observacao")
    @classmethod
    def validar_observacao(cls, valor: str) -> str:
        limpo = validar_texto_livre_seguro(valor, nome_campo="observacao")
        if len(limpo) < 5:
            raise RequisicaoInvalidaError(
                "Observação deve conter pelo menos 5 caracteres úteis."
            )
        return limpo


class RejeitarPedidoIn(BaseModel):
    """Payload de rejeição de pedido exigindo motivo formal obrigatório."""

    model_config = ConfigDict(extra="forbid")

    motivo: str = Field(..., max_length=2000)

    @field_validator("motivo")
    @classmethod
    def validar_motivo(cls, valor: str) -> str:
        limpo = validar_texto_livre_seguro(valor, nome_campo="motivo")
        if len(limpo) < 10:
            raise RequisicaoInvalidaError(
                "Motivo obrigatório (mínimo de 10 caracteres) para rejeitar o pedido."
            )
        return limpo


class AvancarStatusIn(BaseModel):
    """Payload para avanço controlado na máquina de estados STAPI."""

    model_config = ConfigDict(extra="forbid")

    novo_status: StatusPedido
    observacao: str = Field(default="", max_length=2000)
    visivel_solicitante: bool = True

    @field_validator("observacao")
    @classmethod
    def validar_observacao(cls, valor: str) -> str:
        return validar_texto_livre_seguro(valor, nome_campo="observacao")


class ConcluirIngestaoIn(BaseModel):
    """Payload de conclusão de coleta (EM_COLETA -> ENTREGUE) com catalogação COG leve."""

    model_config = ConfigDict(extra="forbid")

    stac_id: str | None = Field(default=None, max_length=128)
    classificacao: ClassificacaoCena = ClassificacaoCena.ABERTA
    origem_restricao: str | None = Field(default=None, max_length=255)
    referencia_bruta_zona3: str | None = Field(default=None, max_length=512)
    data_aquisicao: datetime | None = None
    geometria_footprint: dict[str, Any] | None = None
    polarizacoes_disponiveis: list[str] = Field(default_factory=list)
    metadados_stac: dict[str, Any] = Field(default_factory=dict)
    autorizar_solicitante_automaticamente: bool = True
    observacao: str = Field(
        default="Coleta concluída e ativo leve COG catalogado no acervo STAC.",
        max_length=2000,
    )

    @field_validator("geometria_footprint")
    @classmethod
    def validar_footprint(cls, valor: dict[str, Any] | None) -> dict[str, Any] | None:
        if valor is None:
            return None
        sanitizar_objeto_geojson(valor)
        return valor

    @field_validator("stac_id", "origem_restricao", "referencia_bruta_zona3")
    @classmethod
    def validar_campos_texto_opcionais(cls, valor: str | None) -> str | None:
        if valor is None:
            return None
        limpo = validar_texto_livre_seguro(valor, nome_campo="ingestao")
        return limpo or None

    @field_validator("observacao")
    @classmethod
    def validar_observacao(cls, valor: str) -> str:
        limpo = validar_texto_livre_seguro(valor, nome_campo="observacao")
        return limpo or "Coleta concluída e ativo leve COG catalogado no acervo STAC."


class ConcluirIngestaoOut(BaseModel):
    """Confirmação de ingestão COG catalogada e conclusão do pedido."""

    model_config = ConfigDict(extra="forbid")

    pedido: PedidoImageamentoEngenheiroOut
    cena_catalogada: CenaCompletaOut
    dado_bruto_preservado_zona3: Literal[True] = True
