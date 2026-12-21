"""Endpoints de autenticação (/auth/me, /auth/dev-users, /auth/dev-token)."""

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import extrair_contexto_requisicao, get_current_active_user
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.exceptions import NaoAutenticadoError, RequisicaoInvalidaError
from app.core.security import criar_token_dev_jwt
from app.models.auditoria import DecisaoAuditoria, SeveridadeAlerta
from app.models.usuario import (
    EscopoDescobertaRestrita,
    PerfilUsuario,
    StatusConta,
    Usuario,
)
from app.schemas.auth import DevTokenOut, DevTokenRequest, DevUserOut, UsuarioMeOut
from app.services.audit_service import registrar_alerta_seguranca, registrar_evento_auditoria
from app.services.permissions import validar_conta_ativa

router = APIRouter(prefix="/auth", tags=["Autenticação"])


def _para_dev_user_out(usuario: Usuario) -> DevUserOut:
    return DevUserOut(
        id=usuario.id,
        email=usuario.email,
        nome=usuario.nome,
        organizacao=usuario.organizacao,
        perfil=PerfilUsuario(usuario.perfil),
        status_conta=StatusConta(usuario.status_conta),
        escopo_descoberta_restrita=EscopoDescobertaRestrita(usuario.escopo_descoberta_restrita),
        quantidade_cenas_restritas_autorizadas=len(usuario.cenas_restritas_autorizadas_ids or []),
    )


def _garantir_modo_dev(settings: Settings) -> None:
    if settings.AUTH_MODE != "DEV_AUTH_SWITCH":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "codigo_erro": "ROTA_INDISPONIVEL",
                "mensagem": "Endpoint de troca DEV desativado neste ambiente.",
            },
        )


@router.get("/me", response_model=UsuarioMeOut, summary="Dados e capacidades da sessão ativa")
async def obter_usuario_atual(
    usuario: Usuario = Depends(get_current_active_user),
) -> UsuarioMeOut:
    perfil = PerfilUsuario(usuario.perfil)
    qtd_autorizadas = len(usuario.cenas_restritas_autorizadas_ids or [])
    pode_restrito = perfil == PerfilUsuario.ENGENHEIRO_COPE or (
        perfil == PerfilUsuario.SOLICITANTE and qtd_autorizadas > 0
    )
    return UsuarioMeOut(
        id=usuario.id,
        email=usuario.email,
        nome=usuario.nome,
        organizacao=usuario.organizacao,
        perfil=perfil,
        status_conta=StatusConta(usuario.status_conta),
        escopo_descoberta_restrita=EscopoDescobertaRestrita(usuario.escopo_descoberta_restrita),
        quantidade_cenas_restritas_autorizadas=qtd_autorizadas,
        ultimo_acesso_em=usuario.ultimo_acesso_em,
        pode_acessar_conteudo_restrito=pode_restrito,
        pode_gerenciar_triagem=(perfil == PerfilUsuario.ENGENHEIRO_COPE),
        bloqueio_segregacao_admin_restrita=(perfil == PerfilUsuario.ADMIN),
    )


@router.get(
    "/dev-users",
    response_model=list[DevUserOut],
    summary="Lista personas sintéticas para DEV_AUTH_SWITCH",
)
async def listar_usuarios_dev(
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> list[DevUserOut]:
    _garantir_modo_dev(settings)
    resultado = await db.execute(select(Usuario).order_by(Usuario.perfil, Usuario.email))
    usuarios = resultado.scalars().all()
    return [_para_dev_user_out(u) for u in usuarios]


@router.post(
    "/dev-token",
    response_model=DevTokenOut,
    summary="Emite JWT DEV para troca controlada de perfil em homologação",
)
async def emitir_token_dev(
    body: DevTokenRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> DevTokenOut:
    _garantir_modo_dev(settings)
    if body.usuario_id is None and not body.email:
        raise RequisicaoInvalidaError("Informe usuario_id ou email para emitir token DEV.")

    stmt = select(Usuario)
    if body.usuario_id is not None:
        stmt = stmt.where(Usuario.id == body.usuario_id)
    else:
        stmt = stmt.where(Usuario.email == body.email.strip().lower())

    usuario = (await db.execute(stmt)).scalar_one_or_none()
    if usuario is None:
        raise NaoAutenticadoError("Persona DEV não encontrada.")

    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    try:
        validar_conta_ativa(usuario)
    except Exception:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="DEV_TOKEN_EMITIR",
            recurso_tipo="SESSAO",
            recurso_id=str(usuario.id),
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=f"CONTA_{usuario.status_conta}",
        )
        if usuario.status_conta == StatusConta.BLOQUEADA.value:
            await registrar_alerta_seguranca(
                db,
                severidade=SeveridadeAlerta.ALTA,
                categoria_etir="TENTATIVA_EMISSAO_TOKEN_CONTA_BLOQUEADA",
                usuario_id=usuario.id,
                ip_origem=ip_origem,
                resumo_ptbr=f"Tentativa de emissão de token DEV para conta BLOQUEADA ({usuario.email}).",
                logs_relacionados_ids=[log.id],
            )
        await db.commit()
        raise

    token, expira_em = criar_token_dev_jwt(
        usuario_id=usuario.id,
        email=usuario.email,
        perfil=usuario.perfil,
        settings=settings,
    )
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="DEV_TOKEN_EMITIR",
        recurso_tipo="SESSAO",
        recurso_id=str(usuario.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="DEV_AUTH_SWITCH",
    )
    await db.commit()

    return DevTokenOut(
        access_token=token,
        expira_em=expira_em,
        usuario=_para_dev_user_out(usuario),
    )
