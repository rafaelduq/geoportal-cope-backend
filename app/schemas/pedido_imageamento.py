"""Schemas segregados de pedidos_imageamento alinhados aos 7 status do frontend."""

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.exceptions import RequisicaoInvalidaError
from app.models.pedido_imageamento import (
    ModalidadePedido,
    PrioridadePedido,
    StatusPedido,
    mapear_status_para_stapi,
)
from app.schemas.cena_stac import CenaCompletaOut, CenaRestritaDescobertaOut
from app.schemas.geometria import AoiSanitizadaOut
from app.services.geo_sanitizer import sanitizar_objeto_geojson, validar_texto_livre_seguro
from app.services.permissions import extrair_geojson_geometria


def _normalizar_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extrair_geometria_aoi_modelo(pedido: Any, bbox_aoi: list[float] | None) -> dict[str, Any] | None:
    geom = getattr(pedido, "geometria_aoi", None)
    if geom is None:
        return None
    return extrair_geojson_geometria(geom, bbox_aoi or [-180.0, -90.0, 180.0, 90.0])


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
    prioridade: PrioridadePedido = PrioridadePedido.MEDIA
    finalidade: str | None = None
    orgao_demandante: str | None = None
    bbox_aoi: list[float] | None = None
    geometria_aoi: dict[str, Any] | None = None
    janela_inicio: datetime | None = None
    janela_fim: datetime | None = None
    justificativa: str
    motivo_rejeicao: str | None = None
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
        prioridade_raw = getattr(pedido, "prioridade", None) or PrioridadePedido.MEDIA.value
        bbox_raw = getattr(pedido, "bbox_aoi", None)
        bbox_aoi = [float(c) for c in bbox_raw] if bbox_raw is not None else None
        return cls(
            id=pedido.id,
            protocolo=pedido.protocolo,
            solicitante_id=pedido.solicitante_id,
            sistema_espacial_id=pedido.sistema_espacial_id,
            cena_stac_id=pedido.cena_stac_id,
            modalidade=ModalidadePedido(pedido.modalidade),
            status=status_enum,
            status_stapi=pedido.status_stapi or mapear_status_para_stapi(status_enum),
            prioridade=PrioridadePedido(prioridade_raw),
            finalidade=getattr(pedido, "finalidade", None),
            orgao_demandante=getattr(pedido, "orgao_demandante", None),
            bbox_aoi=bbox_aoi,
            geometria_aoi=_extrair_geometria_aoi_modelo(pedido, bbox_aoi),
            janela_inicio=pedido.janela_inicio,
            janela_fim=pedido.janela_fim,
            justificativa=pedido.justificativa,
            motivo_rejeicao=getattr(pedido, "motivo_rejeicao", None),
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
    prioridade: PrioridadePedido = PrioridadePedido.MEDIA
    finalidade: str | None = None
    orgao_demandante: str | None = None
    bbox_aoi: list[float] | None = None
    geometria_aoi: dict[str, Any] | None = None
    janela_inicio: datetime | None = None
    janela_fim: datetime | None = None
    justificativa: str
    motivo_rejeicao: str | None = None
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
        prioridade_raw = getattr(pedido, "prioridade", None) or PrioridadePedido.MEDIA.value
        bbox_raw = getattr(pedido, "bbox_aoi", None)
        bbox_aoi = [float(c) for c in bbox_raw] if bbox_raw is not None else None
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
            prioridade=PrioridadePedido(prioridade_raw),
            finalidade=getattr(pedido, "finalidade", None),
            orgao_demandante=getattr(pedido, "orgao_demandante", None),
            bbox_aoi=bbox_aoi,
            geometria_aoi=_extrair_geometria_aoi_modelo(pedido, bbox_aoi),
            janela_inicio=pedido.janela_inicio,
            janela_fim=pedido.janela_fim,
            justificativa=pedido.justificativa,
            motivo_rejeicao=getattr(pedido, "motivo_rejeicao", None),
            parametros_solicitados=pedido.parametros_solicitados or {},
            possui_cobertura_acervo_oculta=bool(pedido.possui_cobertura_acervo_oculta),
            ordem_externa_zona3_id=pedido.ordem_externa_zona3_id,
            historico=historico_completo,
            criado_em=pedido.criado_em,
            atualizado_em=pedido.atualizado_em,
        )


class VerificarAcervoIn(BaseModel):
    """Payload de pré-verificação espacial anti-duplicidade antes da abertura do pedido."""

    model_config = ConfigDict(extra="forbid")

    geometria_aoi: dict[str, Any]
    sistema_espacial_id: UUID | None = None
    sistema_codigo: str | None = Field(default=None, max_length=64)
    tipo_sensor: str | None = Field(default=None, max_length=50)
    polarizacoes: list[str] | None = None
    janela_inicio: datetime | None = None
    janela_fim: datetime | None = None

    @field_validator("geometria_aoi")
    @classmethod
    def validar_geometria(cls, valor: dict[str, Any]) -> dict[str, Any]:
        sanitizar_objeto_geojson(valor)
        return valor

    @model_validator(mode="after")
    def validar_janela(self) -> "VerificarAcervoIn":
        self.janela_inicio = _normalizar_utc(self.janela_inicio)
        self.janela_fim = _normalizar_utc(self.janela_fim)
        if (
            self.janela_inicio is not None
            and self.janela_fim is not None
            and self.janela_fim <= self.janela_inicio
        ):
            raise RequisicaoInvalidaError(
                "A data/hora 'janela_fim' deve ser estritamente posterior a 'janela_inicio'."
            )
        return self


class VerificarAcervoOut(BaseModel):
    """Recomendação anti-duplicidade segura (sem canal lateral para cenas SILENCIOSO)."""

    model_config = ConfigDict(extra="forbid")

    modalidade_recomendada: ModalidadePedido
    aoi_sanitizada: AoiSanitizadaOut
    cenas_acessiveis: list[CenaCompletaOut] = Field(default_factory=list)
    cenas_restritas_descoberta: list[CenaRestritaDescobertaOut] = Field(default_factory=list)
    mensagem_ptbr: str


class CriarPedidoIn(BaseModel):
    """Payload para criação de pedido STAPI nas 3 modalidades previstas."""

    model_config = ConfigDict(extra="forbid")

    modalidade: ModalidadePedido
    sistema_espacial_id: UUID | None = None
    cena_stac_id: UUID | None = None
    geometria_aoi: dict[str, Any] | None = None
    janela_inicio: datetime | None = None
    janela_fim: datetime | None = None
    prioridade: PrioridadePedido = PrioridadePedido.MEDIA
    finalidade: str | None = Field(default=None, max_length=120)
    orgao_demandante: str | None = Field(default=None, max_length=255)
    justificativa: str = Field(..., max_length=4000)
    parametros_solicitados: dict[str, Any] = Field(default_factory=dict)

    @field_validator("geometria_aoi")
    @classmethod
    def validar_geometria_opcional(cls, valor: dict[str, Any] | None) -> dict[str, Any] | None:
        if valor is None:
            return None
        sanitizar_objeto_geojson(valor)
        return valor

    @field_validator("justificativa")
    @classmethod
    def validar_justificativa(cls, valor: str) -> str:
        limpo = validar_texto_livre_seguro(valor, nome_campo="justificativa")
        if len(limpo) < 10:
            raise RequisicaoInvalidaError(
                "Justificativa obrigatória com pelo menos 10 caracteres úteis."
            )
        return limpo

    @field_validator("finalidade")
    @classmethod
    def validar_finalidade(cls, valor: str | None) -> str | None:
        if valor is None:
            return None
        limpo = validar_texto_livre_seguro(valor, nome_campo="finalidade")
        return limpo or None

    @field_validator("orgao_demandante")
    @classmethod
    def validar_orgao(cls, valor: str | None) -> str | None:
        if valor is None:
            return None
        limpo = validar_texto_livre_seguro(valor, nome_campo="orgao_demandante")
        return limpo or None

    @model_validator(mode="after")
    def validar_regras_modalidade(self) -> "CriarPedidoIn":
        self.janela_inicio = _normalizar_utc(self.janela_inicio)
        self.janela_fim = _normalizar_utc(self.janela_fim)

        if (
            self.janela_inicio is not None
            and self.janela_fim is not None
            and self.janela_fim <= self.janela_inicio
        ):
            raise RequisicaoInvalidaError(
                "A data/hora 'janela_fim' deve ser estritamente posterior a 'janela_inicio'."
            )

        if self.modalidade == ModalidadePedido.NOVA_COLETA:
            if self.geometria_aoi is None:
                raise RequisicaoInvalidaError(
                    "Pedidos de NOVA_COLETA exigem 'geometria_aoi' (GeoJSON Polygon WGS84)."
                )
            if self.sistema_espacial_id is None:
                raise RequisicaoInvalidaError(
                    "Pedidos de NOVA_COLETA exigem 'sistema_espacial_id' cadastrado."
                )
            if self.janela_inicio is None or self.janela_fim is None:
                raise RequisicaoInvalidaError(
                    "Pedidos de NOVA_COLETA exigem 'janela_inicio' e 'janela_fim'."
                )
            if self.cena_stac_id is not None:
                raise RequisicaoInvalidaError(
                    "Pedidos de NOVA_COLETA não devem informar 'cena_stac_id'."
                )
        else:
            if self.cena_stac_id is None:
                raise RequisicaoInvalidaError(
                    f"Pedidos de {self.modalidade.value} exigem 'cena_stac_id'."
                )
        return self


class ListaPedidosSolicitantePaginadaOut(BaseModel):
    """Lista paginada sanitizada para o perfil SOLICITANTE."""

    model_config = ConfigDict(extra="forbid")

    total: int
    limit: int
    offset: int
    itens: list[PedidoImageamentoSolicitanteOut]


class ListaPedidosEngenheiroPaginadaOut(BaseModel):
    """Lista paginada operacional para o perfil ENGENHEIRO_COPE."""

    model_config = ConfigDict(extra="forbid")

    total: int
    limit: int
    offset: int
    itens: list[PedidoImageamentoEngenheiroOut]
