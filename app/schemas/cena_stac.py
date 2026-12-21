"""Schemas discriminados de cenas STAC (blindagem estrutural contra vazamento de sigilo)."""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.cena_stac import ClassificacaoCena


class OperacaoConteudoCena(StrEnum):
    """Operações sensíveis controladas pelo gatekeeper server-side."""

    DOWNLOAD_COG = "DOWNLOAD_COG"
    RECORTE_AOI = "RECORTE_AOI"
    VISUALIZAR_TILES = "VISUALIZAR_TILES"


class CenaCompletaOut(BaseModel):
    """Projeção completa para cenas ABERTA ou RESTRITA formalmente autorizada."""

    model_config = ConfigDict(extra="forbid")

    tipo_projecao: Literal["COMPLETA"] = "COMPLETA"
    id: UUID
    stac_id: str
    sistema_espacial_id: UUID
    sistema_espacial_codigo: str
    tipo_sensor: str
    data_aquisicao: datetime
    classificacao: ClassificacaoCena
    bbox: list[float] = Field(..., min_length=4, max_length=4)
    geometria: dict[str, Any]
    polarizacoes_disponiveis: list[str]
    tamanho_estimado_mb: Decimal
    file_checksum_sha256: str
    cog_bucket: str
    cog_key: str
    thumbnail_key: str | None = None
    links_conteudo: dict[str, str] = Field(default_factory=dict)
    metadados_stac: dict[str, Any] = Field(default_factory=dict)


class CenaRestritaDescobertaOut(BaseModel):
    """Projeção regional de descoberta (grade de 0,5°).

    Por construção, NÃO possui campos de bbox real, geometria exata,
    miniatura, URL/chave COG, checksum SHA-256, origem da restrição
    ou referência bruta da Zona 3.
    """

    model_config = ConfigDict(extra="forbid")

    tipo_projecao: Literal["DESCOBERTA_REGIONAL_05"] = "DESCOBERTA_REGIONAL_05"
    id: UUID
    classificacao: Literal["RESTRITA"] = "RESTRITA"
    sistema_espacial_codigo: str
    tipo_sensor: str
    data_aquisicao: datetime
    polarizacoes_disponiveis: list[str]
    bbox_regional_05: list[float] = Field(..., min_length=4, max_length=4)
    envelope_regional_05: dict[str, Any]
    requer_liberacao_acesso: Literal[True] = True


CenaProjetadaOut = Annotated[
    CenaCompletaOut | CenaRestritaDescobertaOut,
    Field(discriminator="tipo_projecao"),
]


class ListaCenasPaginadaOut(BaseModel):
    """Envelope paginado do catálogo /api/v1/cenas."""

    model_config = ConfigDict(extra="forbid")

    total: int
    limit: int
    offset: int
    itens: list[CenaProjetadaOut]


class SolicitacaoAcessoConteudoIn(BaseModel):
    """Pedido de validação de autorização para operação sobre conteúdo COG."""

    model_config = ConfigDict(extra="forbid")

    operacao: OperacaoConteudoCena


class AutorizacaoConteudoOut(BaseModel):
    """Confirmação server-side de autorização para download, recorte ou tiles."""

    model_config = ConfigDict(extra="forbid")

    autorizado: Literal[True] = True
    cena_id: UUID
    operacao: OperacaoConteudoCena
    classificacao: ClassificacaoCena
    cog_bucket: str
    cog_key: str
    mensagem: str
