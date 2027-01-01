"""Schemas Pydantic v2 do Painel de Indicadores (GET /api/v1/indicadores)."""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.pedido_imageamento import PrioridadePedido, StatusPedido
from app.models.usuario import PerfilUsuario


class PeriodoIndicadores(StrEnum):
    """Janela temporal de agregação do Painel de Indicadores."""

    SETE_DIAS = "7d"
    TRINTA_DIAS = "30d"
    NOVENTA_DIAS = "90d"
    TUDO = "tudo"


class FiltroSensorIndicadores(StrEnum):
    """Filtro macro por família de sensor no Painel de Indicadores."""

    TODOS = "TODOS"
    SAR = "SAR"
    OPTICO = "OPTICO"
    COMERCIAL = "COMERCIAL"


class EtapaFunilIndicadores(StrEnum):
    """Etapas ordenadas do funil operacional de pedidos."""

    ENTRADA = "ENTRADA"
    TRIAGEM = "TRIAGEM"
    APROVADO = "APROVADO"
    EM_COLETA = "EM_COLETA"
    ENTREGUE = "ENTREGUE"
    REJEITADO = "REJEITADO"


class StatusIntegridadeEntrega(StrEnum):
    """Estado consolidado de integridade e entrega na rastreabilidade recente."""

    INTEGRIDADE_VERIFICADA = "INTEGRIDADE_VERIFICADA"
    DISPONIVEL_ACERVO = "DISPONIVEL_ACERVO"
    EM_PREPARO = "EM_PREPARO"
    FALHA_ENTREGA = "FALHA_ENTREGA"
    PENDENTE = "PENDENTE"
    NAO_APLICAVEL = "NAO_APLICAVEL"


class IndicadoresKpisOut(BaseModel):
    """Indicadores-chave consolidados no escopo autorizado do usuário."""

    model_config = ConfigDict(extra="forbid")

    total_demandas: int
    em_aberto: int
    atendidas: int
    rejeitadas: int
    taxa_atendimento_pct: float
    taxa_aproveitamento_acervo_pct: float
    duplicidades_evitadas: int
    tempo_medio_entrega_horas: float | None = None
    imagens_disponiveis_acervo: int
    imagens_adquiridas_periodo: int


class EtapaFunilOut(BaseModel):
    """Quantidade e percentual de demandas em uma etapa do funil."""

    model_config = ConfigDict(extra="forbid")

    etapa: EtapaFunilIndicadores
    quantidade: int
    percentual: float


class TemposPorEtapaOut(BaseModel):
    """Tempo médio em horas por etapa do funil (null quando sem amostra)."""

    model_config = ConfigDict(extra="forbid")

    ENTRADA: float | None = None
    TRIAGEM: float | None = None
    APROVADO: float | None = None
    EM_COLETA: float | None = None


class VolumeSensorOut(BaseModel):
    """Totais agregados de pedidos e cenas para uma família de sensor."""

    model_config = ConfigDict(extra="forbid")

    total_pedidos: int = 0
    total_cenas: int = 0


class DistribuicaoPorSensorOut(BaseModel):
    """Distribuição consolidada nas famílias SAR, OPTICO e COMERCIAL."""

    model_config = ConfigDict(extra="forbid")

    SAR: VolumeSensorOut = Field(default_factory=VolumeSensorOut)
    OPTICO: VolumeSensorOut = Field(default_factory=VolumeSensorOut)
    COMERCIAL: VolumeSensorOut = Field(default_factory=VolumeSensorOut)


class CargaSistemaOut(BaseModel):
    """Carga operacional e acervo visível por sistema espacial ativo."""

    model_config = ConfigDict(extra="forbid")

    codigo: str
    nome: str
    tipo_sensor: str
    cenas_catalogadas: int
    pedidos_ativos: int


class OrgaoDemandanteOut(BaseModel):
    """Volume agregado de demandas por órgão demandante."""

    model_config = ConfigDict(extra="forbid")

    orgao: str
    total_pedidos: int
    percentual: float


class DistribuicaoPrioridadeOut(BaseModel):
    """Contagem de demandas por nível de prioridade operacional."""

    model_config = ConfigDict(extra="forbid")

    CRITICA: int = 0
    ALTA: int = 0
    MEDIA: int = 0
    BAIXA: int = 0


class RegiaoDemandadaOut(BaseModel):
    """Agregação macro por região sem exposição de coordenadas exatas."""

    model_config = ConfigDict(extra="forbid")

    regiao: str
    total_pedidos: int
    percentual: float


class EntregasPorModalidadeOut(BaseModel):
    """Distribuição de entregas concluídas por modalidade de empacotamento."""

    model_config = ConfigDict(extra="forbid")

    DOWNLOAD_COMPLETO: int = 0
    CLIP_AND_SHIP: int = 0
    SFTP_ASSINCRONO: int = 0


class EntregasIndicadoresOut(BaseModel):
    """Indicadores de entregas concluídas e verificação de integridade SHA-256."""

    model_config = ConfigDict(extra="forbid")

    total_concluidas: int
    integridade_verificada_pct: float
    por_modalidade: EntregasPorModalidadeOut = Field(default_factory=EntregasPorModalidadeOut)


class CenaVinculadaResumoOut(BaseModel):
    """Referência mínima da cena vinculada quando autorizada ao perfil."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    codigo: str


class RastreabilidadePedidoOut(BaseModel):
    """Linha sanitizada de rastreabilidade recente de um pedido no escopo."""

    model_config = ConfigDict(extra="forbid")

    pedido_id: UUID
    protocolo: str
    titulo: str
    orgao: str
    status_atual: StatusPedido
    prioridade: PrioridadePedido
    tempo_decorrido_horas: float
    cena_vinculada: CenaVinculadaResumoOut | None = None
    status_integridade_entrega: StatusIntegridadeEntrega
    marcos_concluidos: list[str] = Field(default_factory=list)


class AlertasPorSeveridadeOut(BaseModel):
    """Distribuição de alertas de segurança por severidade ETIR."""

    model_config = ConfigDict(extra="forbid")

    CRITICA: int = 0
    ALTA: int = 0
    MEDIA: int = 0
    BAIXA: int = 0


class HigieneContasIndicadoresOut(BaseModel):
    """Resumo de higiene de contas exclusivo do perfil ADMIN."""

    model_config = ConfigDict(extra="forbid")

    admins_ativos: int
    limite_admins: int
    inativas_mais_90d: int
    bloqueadas: int


class AuditoriaPeriodoOut(BaseModel):
    """Totais da trilha append-only de auditoria no período consultado."""

    model_config = ConfigDict(extra="forbid")

    total_eventos: int
    autorizados: int
    negados: int


class GovernancaSegurancaOut(BaseModel):
    """Bloco gerencial de segurança e governança (exclusivo para ADMIN)."""

    model_config = ConfigDict(extra="forbid")

    alertas_abertos: int
    alertas_resolvidos: int
    alertas_por_severidade: AlertasPorSeveridadeOut
    alertas_por_categoria: dict[str, int]
    higiene_contas: HigieneContasIndicadoresOut
    auditoria_periodo: AuditoriaPeriodoOut


class IndicadoresResponseOut(BaseModel):
    """Resposta agregada server-side do Painel de Indicadores."""

    model_config = ConfigDict(extra="forbid")

    escopo_perfil: PerfilUsuario
    periodo: PeriodoIndicadores
    sensor: FiltroSensorIndicadores
    gerado_em: datetime
    kpis: IndicadoresKpisOut
    funil: list[EtapaFunilOut]
    tempos_por_etapa: TemposPorEtapaOut
    por_sensor: DistribuicaoPorSensorOut
    carga_sistemas: list[CargaSistemaOut]
    orgaos_demandantes: list[OrgaoDemandanteOut]
    por_prioridade: DistribuicaoPrioridadeOut
    concorrentes_ativos: int
    regioes_mais_demandadas: list[RegiaoDemandadaOut]
    entregas: EntregasIndicadoresOut
    rastreabilidade_recente: list[RastreabilidadePedidoOut]
    governanca_seguranca: GovernancaSegurancaOut | None = None
