"""Schemas Pydantic de autenticação e sessão."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta


class UsuarioMeOut(BaseModel):
    """Dados do usuário autenticado e capacidades efetivas calculadas no servidor."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    email: str
    nome: str
    organizacao: str
    perfil: PerfilUsuario
    status_conta: StatusConta
    escopo_descoberta_restrita: EscopoDescobertaRestrita
    quantidade_cenas_restritas_autorizadas: int
    ultimo_acesso_em: datetime | None
    pode_acessar_conteudo_restrito: bool
    pode_gerenciar_triagem: bool
    bloqueio_segregacao_admin_restrita: bool


class DevUserOut(BaseModel):
    """Persona sintética disponível no modo DEV_AUTH_SWITCH."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    email: str
    nome: str
    organizacao: str
    perfil: PerfilUsuario
    status_conta: StatusConta
    escopo_descoberta_restrita: EscopoDescobertaRestrita
    quantidade_cenas_restritas_autorizadas: int


class DevTokenRequest(BaseModel):
    """Requisição para emissão de token JWT de teste em modo DEV_AUTH_SWITCH."""

    model_config = ConfigDict(extra="forbid")

    usuario_id: UUID | None = None
    email: str | None = None


class DevTokenOut(BaseModel):
    """Resposta com token JWT de sessão DEV."""

    model_config = ConfigDict(extra="forbid")

    access_token: str
    token_type: str = "bearer"
    expira_em: datetime
    usuario: DevUserOut
