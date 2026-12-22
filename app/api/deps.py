"""Dependências compartilhadas de sessão, autenticação fail-closed e auditoria."""

from datetime import datetime, timezone
from uuid import uuid4

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.exceptions import (
    AcessoNegadoError,
    ContaInativaOuBloqueadaError,
    NaoAutenticadoError,
)
from app.core.security import obter_auth_provider
from app.models.auditoria import DecisaoAuditoria, SeveridadeAlerta
from app.models.usuario import PerfilUsuario, StatusConta, Usuario
from app.services.audit_service import registrar_alerta_seguranca, registrar_evento_auditoria
from app.services.permissions import validar_conta_ativa


def extrair_contexto_requisicao(request: Request) -> tuple[str, str, str]:
    """Extrai correlation_id, IP de origem e user-agent para auditoria."""
    correlation_id = (
        request.headers.get("X-Correlation-Id", "").strip()
        or getattr(request.state, "correlation_id", "")
        or uuid4().hex
    )
    forwarded_for = request.headers.get("X-Forwarded-For", "").strip()
    if forwarded_for:
        ip_origem = forwarded_for.split(",")[0].strip()
    elif request.client and request.client.host:
        ip_origem = request.client.host
    else:
        ip_origem = "desconhecido"
    user_agent = request.headers.get("User-Agent", "")
    return correlation_id, ip_origem, user_agent


async def get_current_active_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Usuario:
    """Resolve identidade, valida status_conta == ATIVA e audita tentativas negadas."""
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    provider = obter_auth_provider(settings)
    claims = await provider.resolver_identidade(request)

    stmt = select(Usuario)
    if claims.user_id is not None:
        stmt = stmt.where(Usuario.id == claims.user_id)
    elif claims.oidc_subject:
        stmt = stmt.where(Usuario.oidc_subject == claims.oidc_subject)
    elif claims.email:
        stmt = stmt.where(Usuario.email == claims.email.lower())
    else:
        raise NaoAutenticadoError("Identidade incompleta na credencial fornecida.")

    usuario = (await db.execute(stmt)).scalar_one_or_none()
    if usuario is None:
        await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=None,
            perfil_snapshot="DESCONHECIDO",
            status_conta_snapshot="INEXISTENTE",
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="AUTENTICACAO",
            recurso_tipo="SESSAO",
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo="USUARIO_NAO_ENCONTRADO",
            detalhes={"metodo": claims.metodo_autenticacao},
        )
        await db.commit()
        raise NaoAutenticadoError("Usuário não localizado para a credencial informada.")

    try:
        validar_conta_ativa(usuario)
    except ContaInativaOuBloqueadaError as exc:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="AUTENTICACAO",
            recurso_tipo="SESSAO",
            recurso_id=str(usuario.id),
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=f"CONTA_{usuario.status_conta}",
            detalhes={"metodo": claims.metodo_autenticacao, "rota": request.url.path},
        )
        if usuario.status_conta == StatusConta.BLOQUEADA.value:
            await registrar_alerta_seguranca(
                db,
                severidade=SeveridadeAlerta.ALTA,
                categoria_etir="TENTATIVA_ACESSO_CONTA_BLOQUEADA",
                usuario_id=usuario.id,
                ip_origem=ip_origem,
                resumo_ptbr=(
                    f"Tentativa de acesso com conta BLOQUEADA ({usuario.email}) "
                    f"na rota {request.url.path}."
                ),
                logs_relacionados_ids=[log.id],
                evidencias={"rota": request.url.path, "metodo_http": request.method},
            )
        elif request.url.path.startswith(
            (f"{settings.API_V1_PREFIX}/fila-cope", f"{settings.API_V1_PREFIX}/admin")
        ):
            await registrar_alerta_seguranca(
                db,
                severidade=SeveridadeAlerta.MEDIA,
                categoria_etir="ACESSO_FORA_ESCOPO",
                usuario_id=usuario.id,
                ip_origem=ip_origem,
                resumo_ptbr=(
                    f"Tentativa de acesso com conta {usuario.status_conta} ({usuario.email}) "
                    f"à rota restrita ({request.url.path})."
                ),
                logs_relacionados_ids=[log.id],
                evidencias={"rota": request.url.path, "metodo_http": request.method},
            )
        await db.commit()
        raise exc

    usuario.ultimo_acesso_em = datetime.now(timezone.utc)
    await db.commit()
    return usuario


def require_profiles(*perfis_permitidos: PerfilUsuario):
    """Dependência auxiliar para restringir endpoints por perfil."""
    permitidos = {perfil.value for perfil in perfis_permitidos}

    async def _verificar(usuario: Usuario = Depends(get_current_active_user)) -> Usuario:
        if usuario.perfil not in permitidos:
            raise AcessoNegadoError(
                "Seu perfil não possui autorização para executar esta operação."
            )
        return usuario

    return _verificar


def require_fila_cope_access(*perfis_permitidos: PerfilUsuario):
    """Guarda fail-closed auditada para rotas /api/v1/fila-cope/* com alerta ETIR."""
    permitidos = {perfil.value for perfil in perfis_permitidos}

    async def _verificar_fila(
        request: Request,
        db: AsyncSession = Depends(get_db),
        usuario: Usuario = Depends(get_current_active_user),
    ) -> Usuario:
        correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
        try:
            validar_conta_ativa(usuario)
        except ContaInativaOuBloqueadaError as exc:
            log = await registrar_evento_auditoria(
                db,
                correlation_id=correlation_id,
                usuario_id=getattr(usuario, "id", None),
                perfil_snapshot=str(getattr(usuario, "perfil", "DESCONHECIDO")),
                status_conta_snapshot=str(getattr(usuario, "status_conta", "DESCONHECIDO")),
                ip_origem=ip_origem,
                user_agent=user_agent,
                acao="FILA_COPE_ACESSO",
                recurso_tipo="FILA_COPE",
                recurso_id=request.url.path[:128],
                decisao=DecisaoAuditoria.NEGADO,
                motivo_codigo=f"CONTA_{getattr(usuario, 'status_conta', 'INVALIDA')}",
                detalhes={"rota": request.url.path, "metodo_http": request.method},
            )
            await registrar_alerta_seguranca(
                db,
                severidade=SeveridadeAlerta.ALTA,
                categoria_etir="ACESSO_FORA_ESCOPO",
                usuario_id=getattr(usuario, "id", None),
                ip_origem=ip_origem,
                resumo_ptbr=(
                    f"Tentativa de acesso à Fila do COPE com conta não ativa "
                    f"({getattr(usuario, 'email', 'desconhecido')}) em {request.url.path}."
                ),
                logs_relacionados_ids=[log.id],
                evidencias={"rota": request.url.path, "metodo_http": request.method},
            )
            await db.commit()
            raise exc

        if usuario.perfil not in permitidos:
            log = await registrar_evento_auditoria(
                db,
                correlation_id=correlation_id,
                usuario_id=usuario.id,
                perfil_snapshot=usuario.perfil,
                status_conta_snapshot=usuario.status_conta,
                ip_origem=ip_origem,
                user_agent=user_agent,
                acao="FILA_COPE_ACESSO",
                recurso_tipo="FILA_COPE",
                recurso_id=request.url.path[:128],
                decisao=DecisaoAuditoria.NEGADO,
                motivo_codigo="ACESSO_FORA_ESCOPO",
                detalhes={
                    "rota": request.url.path,
                    "metodo_http": request.method,
                    "perfis_permitidos": sorted(permitidos),
                },
            )
            await registrar_alerta_seguranca(
                db,
                severidade=SeveridadeAlerta.ALTA,
                categoria_etir="ACESSO_FORA_ESCOPO",
                usuario_id=usuario.id,
                ip_origem=ip_origem,
                resumo_ptbr=(
                    f"Tentativa de acesso fora de escopo à Fila do COPE ({request.method} "
                    f"{request.url.path}) pelo perfil {usuario.perfil} ({usuario.email})."
                ),
                logs_relacionados_ids=[log.id],
                evidencias={
                    "rota": request.url.path,
                    "metodo_http": request.method,
                    "perfil": usuario.perfil,
                    "perfis_permitidos": sorted(permitidos),
                },
            )
            await db.commit()
            raise AcessoNegadoError(
                "Acesso negado: operação restrita à Fila do Engenheiro COPE."
            )

        return usuario

    return _verificar_fila


require_fila_cope_leitura = require_fila_cope_access(
    PerfilUsuario.ENGENHEIRO_COPE,
    PerfilUsuario.ADMIN,
)
require_engenheiro_cope = require_fila_cope_access(PerfilUsuario.ENGENHEIRO_COPE)


async def require_admin_access(
    request: Request,
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> Usuario:
    """Guarda fail-closed exclusiva para ADMIN com conta ATIVA (auditoria + alerta ETIR)."""
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    try:
        validar_conta_ativa(usuario)
    except ContaInativaOuBloqueadaError as exc:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=getattr(usuario, "id", None),
            perfil_snapshot=str(getattr(usuario, "perfil", "DESCONHECIDO")),
            status_conta_snapshot=str(getattr(usuario, "status_conta", "DESCONHECIDO")),
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="ADMIN_ACESSO",
            recurso_tipo="CONSOLE_ADMIN",
            recurso_id=request.url.path[:128],
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=f"CONTA_{getattr(usuario, 'status_conta', 'INVALIDA')}",
            detalhes={"rota": request.url.path, "metodo_http": request.method},
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.ALTA,
            categoria_etir="ACESSO_FORA_ESCOPO",
            usuario_id=getattr(usuario, "id", None),
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Tentativa de acesso ao Console ADMIN com conta não ativa "
                f"({getattr(usuario, 'email', 'desconhecido')}) em {request.url.path}."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={"rota": request.url.path, "metodo_http": request.method},
        )
        await db.commit()
        raise exc

    if usuario.perfil != PerfilUsuario.ADMIN.value:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="ADMIN_ACESSO",
            recurso_tipo="CONSOLE_ADMIN",
            recurso_id=request.url.path[:128],
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo="ACESSO_FORA_ESCOPO",
            detalhes={
                "rota": request.url.path,
                "metodo_http": request.method,
                "perfis_permitidos": [PerfilUsuario.ADMIN.value],
            },
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.ALTA,
            categoria_etir="ACESSO_FORA_ESCOPO",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Tentativa de acesso fora de escopo ao Console ADMIN ({request.method} "
                f"{request.url.path}) pelo perfil {usuario.perfil} ({usuario.email})."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={
                "rota": request.url.path,
                "metodo_http": request.method,
                "perfil": usuario.perfil,
            },
        )
        await db.commit()
        raise AcessoNegadoError(
            "Acesso negado: operação exclusiva do Console ADMIN."
        )

    return usuario
