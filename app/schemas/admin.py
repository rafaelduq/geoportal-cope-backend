"""Schemas Pydantic do Console ADMIN, Higiene de Contas, Reclassificação e ETIR (Etapa B4)."""

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.auditoria import StatusAlerta
from app.models.cena_stac import ClassificacaoCena
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta
from app.schemas.auditoria import AlertaSegurancaOut, LogAuditoriaOut
from app.schemas.sistema_espacial import SistemaEspacialOut


class UsuarioAdminCreateIn(BaseModel):
    """Payload de criação de usuário pelo Console ADMIN (apenas 3 perfis)."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(..., min_length=5, max_length=255)
    nome: str = Field(..., min_length=2, max_length=255)
    organizacao: str = Field(..., min_length=2, max_length=255)
    perfil: PerfilUsuario
    status_conta: StatusConta = StatusConta.ATIVA
    escopo_descoberta_restrita: EscopoDescobertaRestrita = EscopoDescobertaRestrita.SILENCIOSO
    cenas_restritas_autorizadas_ids: list[UUID] = Field(default_factory=list)
    oidc_subject: str | None = Field(default=None, max_length=255)


class UsuarioAdminUpdateIn(BaseModel):
    """Atualização parcial de cadastro de usuário pelo ADMIN."""

    model_config = ConfigDict(extra="forbid")

    nome: str | None = Field(default=None, min_length=2, max_length=255)
    organizacao: str | None = Field(default=None, min_length=2, max_length=255)
    perfil: PerfilUsuario | None = None
    escopo_descoberta_restrita: EscopoDescobertaRestrita | None = None
    cenas_restritas_autorizadas_ids: list[UUID] | None = None
    oidc_subject: str | None = Field(default=None, max_length=255)


class AlterarStatusContaIn(BaseModel):
    """Bloqueio imediato, inativação ou reativação auditada de conta."""

    model_config = ConfigDict(extra="forbid")

    novo_status: StatusConta
    motivo: str = Field(..., min_length=3, max_length=500)


class UsuarioAdminOut(BaseModel):
    """Visão administrativa de usuário com indicadores de inatividade."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    email: str
    nome: str
    organizacao: str
    perfil: PerfilUsuario
    status_conta: StatusConta
    escopo_descoberta_restrita: EscopoDescobertaRestrita
    cenas_restritas_autorizadas_ids: list[UUID] = Field(default_factory=list)
    oidc_subject: str | None = None
    ultimo_acesso_em: datetime | None = None
    criado_em: datetime
    atualizado_em: datetime
    dias_sem_acesso: int | None = None
    inativo_por_tempo: bool = False


class ListaUsuariosAdminOut(BaseModel):
    """Envelope paginado da gestão administrativa de usuários."""

    model_config = ConfigDict(extra="forbid")

    total: int
    limit: int
    offset: int
    itens: list[UsuarioAdminOut]


class HigieneContasOut(BaseModel):
    """Indicadores de governança e higiene de contas no Console ADMIN."""

    model_config = ConfigDict(extra="forbid")

    total_usuarios: int
    por_perfil: dict[str, int]
    por_status_conta: dict[str, int]
    admins_ativos_count: int
    limiar_alerta_admins_ativos: int
    alerta_excesso_admins_ativos: bool
    limiar_inatividade_dias: int
    contas_ativas_sem_acesso_90d_count: int
    contas_ativas_inativas_90d: list[UsuarioAdminOut]
    contas_inativas_ou_bloqueadas_count: int
    recomendacoes_governanca_ptbr: list[str]


class SistemaEspacialUpdateIn(BaseModel):
    """Atualização dinâmica parcial de sistema espacial."""

    model_config = ConfigDict(extra="forbid")

    nome: str | None = Field(default=None, min_length=2, max_length=150)
    tipo_sensor: str | None = Field(default=None, min_length=2, max_length=50)
    operador: str | None = Field(default=None, min_length=2, max_length=150)
    polarizacoes_bandas_suportadas: list[str] | None = None
    resolucao_espacial_m: Decimal | None = Field(default=None, gt=0)
    suporta_nova_coleta: bool | None = None
    conector_chave: str | None = Field(default=None, min_length=2, max_length=64)
    parametros_conector: dict[str, Any] | None = None
    ativo: bool | None = None


class SistemaEspacialAdminOut(SistemaEspacialOut):
    """Visão administrativa com contagem de vínculos para integridade referencial."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    parametros_conector: dict[str, Any] = Field(default_factory=dict)
    atualizado_em: datetime
    cenas_vinculadas: int = 0
    pedidos_vinculados: int = 0


class RemocaoSistemaOut(BaseModel):
    """Resultado de remoção física ou inativação segura de sistema espacial."""

    model_config = ConfigDict(extra="forbid")

    sistema_id: UUID
    codigo: str
    acao_executada: Literal["REMOVIDO_FISICAMENTE", "INATIVADO_POR_VINCULO"]
    ativo: bool
    mensagem: str


class CenaAdminOut(BaseModel):
    """Visão administrativa sanitizada de cenas para governança e reclassificação.

    Não expõe bbox, geometria exata, envelope, chaves/URLs COG, miniatura,
    checksum SHA-256 ou referência bruta da Zona 3.
    """

    model_config = ConfigDict(extra="forbid")

    id: UUID
    stac_id: str
    sistema_espacial_id: UUID
    sistema_espacial_codigo: str | None = None
    tipo_sensor: str | None = None
    data_aquisicao: datetime
    classificacao: ClassificacaoCena
    origem_restricao: str | None = None
    cog_bucket: str
    polarizacoes_disponiveis: list[str] = Field(default_factory=list)
    tamanho_estimado_mb: Decimal
    criado_em: datetime
    atualizado_em: datetime


class ListaCenasAdminOut(BaseModel):
    """Envelope paginado da listagem administrativa de cenas."""

    model_config = ConfigDict(extra="forbid")

    total: int
    limit: int
    offset: int
    itens: list[CenaAdminOut]


class ReclassificarCenaIn(BaseModel):
    """Solicitação de troca de classificação ABERTA <-> RESTRITA (ADMIN)."""

    model_config = ConfigDict(extra="forbid")

    nova_classificacao: ClassificacaoCena
    origem_restricao: str | None = Field(default=None, max_length=255)
    motivo: str = Field(..., max_length=1000)


class ReclassificarCenaOut(BaseModel):
    """Confirmação sanitizada de reclassificação (sem bbox, geometria ou URL COG)."""

    model_config = ConfigDict(extra="forbid")

    cena_id: UUID
    stac_id: str
    classificacao_anterior: ClassificacaoCena
    classificacao_nova: ClassificacaoCena
    origem_restricao: str | None = None
    bucket_anterior: str
    bucket_novo: str
    motivo: str
    alerta_codigo_incidente: str
    reclassificado_em_utc: datetime


class ListaLogsAuditoriaOut(BaseModel):
    """Envelope paginado de logs append-only."""

    model_config = ConfigDict(extra="forbid")

    total: int
    limit: int
    offset: int
    itens: list[LogAuditoriaOut]


class ListaAlertasSegurancaOut(BaseModel):
    """Envelope paginado de alertas de segurança ETIR."""

    model_config = ConfigDict(extra="forbid")

    total: int
    limit: int
    offset: int
    itens: list[AlertaSegurancaOut]


class AtualizarStatusAlertaIn(BaseModel):
    """Atualização auditada de status de um alerta de segurança."""

    model_config = ConfigDict(extra="forbid")

    novo_status: StatusAlerta
    observacao: str = Field(..., min_length=3, max_length=1000)


class HealthDetalhadoAdminOut(BaseModel):
    """Observabilidade consolidada do Console ADMIN (sem segredos ou URIs internas)."""

    model_config = ConfigDict(extra="forbid")

    status: str
    verificado_em_utc: datetime
    modos_operacao: dict[str, str]
    componentes: dict[str, Any]
    entidades: dict[str, Any]
    jobs_entrega_por_status: dict[str, int]
    alertas_abertos_por_severidade: dict[str, int]
    resumo_higiene_contas: dict[str, Any]
