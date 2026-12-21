"""Interface abstrata SpaceSystemConnector (fronteira com servidores operacionais da Zona 3)."""

from abc import ABC, abstractmethod
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class StatusConectorOut(BaseModel):
    """Situação operacional do conector com a Zona 3."""

    model_config = ConfigDict(extra="forbid")

    modo: str
    disponivel: bool
    detalhe: str


class JanelaPassagemSintetica(BaseModel):
    """Oportunidade de coleta simulada ou consultada na Zona 3."""

    model_config = ConfigDict(extra="forbid")

    sistema_codigo: str
    inicio_utc: datetime
    fim_utc: datetime
    angulo_incidencia_graus: float
    probabilidade_nuvens_pct: float | None = None
    viavel: bool = True


class ReciboOrdemZona3(BaseModel):
    """Recibo de submissão de ordem de coleta ou atendimento na Zona 3."""

    model_config = ConfigDict(extra="forbid")

    ordem_externa_id: str
    protocolo: str
    status_stapi: str
    mensagem: str


class StatusOrdemZona3(BaseModel):
    """Situação atual de uma ordem externa acompanhada nos servidores operacionais."""

    model_config = ConfigDict(extra="forbid")

    ordem_externa_id: str
    status_stapi: str
    progresso_pct: int = Field(..., ge=0, le=100)
    referencia_bruta_zona3: str | None = None


class ResultadoGeracaoCOG(BaseModel):
    """Confirmação de geração e publicação da versão leve em COG."""

    model_config = ConfigDict(extra="forbid")

    bucket_destino: str
    cog_key: str
    file_checksum_sha256: str
    tamanho_estimado_mb: Decimal


class EntregaStagingTemporaria(BaseModel):
    """Resultado da busca sob demanda de produto técnico/bruto para staging com TTL."""

    model_config = ConfigDict(extra="forbid")

    referencia_bruta_zona3: str
    pedido_id: UUID
    destinatario_id: UUID
    staging_bucket: str
    staging_key: str
    formato_produto: str
    checksum_sha256: str
    tamanho_estimado_mb: Decimal
    ttl_horas: int
    expira_em_utc: datetime
    dado_bruto_preservado_zona3: bool = True


class SpaceSystemConnector(ABC):
    """Contrato único para comunicação entre o Geoportal e os servidores da Zona 3.

    O dado bruto/original permanece sempre nos servidores operacionais (Zona 3);
    o Geoportal recebe apenas versões leves em COG ou entregas temporárias em
    staging-deliveries com TTL.
    """

    @abstractmethod
    async def verificar_disponibilidade(self) -> StatusConectorOut:
        """Verifica conectividade e prontidão do adaptador operacional."""

    @abstractmethod
    async def simular_viabilidade_coleta(
        self,
        *,
        sistema_codigo: str,
        geometria_geojson: dict[str, Any],
        janela_inicio: datetime,
        janela_fim: datetime,
        parametros: dict[str, Any] | None = None,
    ) -> list[JanelaPassagemSintetica]:
        """Retorna janelas estimadas de aquisição para a AOI e janela informadas."""

    @abstractmethod
    async def submeter_pedido_zona3(
        self,
        *,
        protocolo: str,
        sistema_codigo: str,
        modalidade: str,
        payload: dict[str, Any],
    ) -> ReciboOrdemZona3:
        """Submete uma ordem de serviço ao sistema operacional da Zona 3."""

    @abstractmethod
    async def consultar_ordem_zona3(self, ordem_externa_id: str) -> StatusOrdemZona3:
        """Consulta o andamento de uma ordem submetida à Zona 3."""

    @abstractmethod
    async def solicitar_publicacao_cog_leve(
        self,
        *,
        referencia_bruta_zona3: str,
        bucket_destino: str,
    ) -> ResultadoGeracaoCOG:
        """Solicita geração da versão leve COG a partir do acervo bruto na Zona 3."""

    @abstractmethod
    async def buscar_produto_para_staging(
        self,
        *,
        referencia_bruta_zona3: str,
        pedido_id: UUID,
        destinatario_id: UUID,
        formato_produto: str = "GeoTIFF-Tecnico",
        recorte_geojson: dict[str, Any] | None = None,
        staging_bucket: str | None = None,
        ttl_horas: int | None = None,
    ) -> EntregaStagingTemporaria:
        """Busca sob demanda o produto técnico na Zona 3 e prepara entrega em staging-deliveries com TTL."""
