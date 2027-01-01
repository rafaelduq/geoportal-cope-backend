"""Rotas exclusivas do Console ADMIN, Higiene de Contas, Reclassificação e Exportação ETIR."""

from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import extrair_contexto_requisicao, require_admin_access
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.exceptions import RecursoNaoEncontradoError
from app.models.auditoria import DecisaoAuditoria, SeveridadeAlerta, StatusAlerta
from app.models.cena_stac import ClassificacaoCena
from app.models.usuario import PerfilUsuario, StatusConta, Usuario
from app.schemas.admin import (
    AlterarStatusContaIn,
    AtualizarStatusAlertaIn,
    HealthDetalhadoAdminOut,
    HigieneContasOut,
    ListaAlertasSegurancaOut,
    ListaCenasAdminOut,
    ListaLogsAuditoriaOut,
    ListaUsuariosAdminOut,
    ReclassificarCenaIn,
    ReclassificarCenaOut,
    RemocaoSistemaOut,
    SistemaEspacialAdminOut,
    SistemaEspacialUpdateIn,
    UsuarioAdminCreateIn,
    UsuarioAdminOut,
    UsuarioAdminUpdateIn,
)
from app.schemas.auditoria import AlertaSegurancaOut
from app.schemas.sistema_espacial import SistemaEspacialCreate
from app.services.admin_service import (
    _serializar_usuario_admin,
    alterar_status_conta_admin,
    atualizar_sistema_admin,
    atualizar_usuario_admin,
    criar_sistema_admin,
    criar_usuario_admin,
    listar_cenas_admin,
    listar_sistemas_admin,
    listar_usuarios_admin,
    obter_health_detalhado_admin,
    obter_indicadores_higiene_contas,
    reclassificar_cena_admin,
    remover_ou_inativar_sistema_admin,
    remover_usuario_admin,
)
from app.services.connectors import get_space_connector
from app.services.etir_service import (
    atualizar_status_alerta,
    exportar_logs_auditoria,
    exportar_pacote_etir,
    listar_alertas_seguranca,
    listar_logs_auditoria,
)
from app.services.storage_service import get_storage_service

router = APIRouter(
    prefix="/admin",
    tags=["Console ADMIN e Governança ETIR"],
    dependencies=[Depends(require_admin_access)],
)


# --- Gestão de Usuários e Higiene de Contas ---


@router.get("/usuarios", response_model=ListaUsuariosAdminOut, summary="Lista usuários com filtro de higiene")
async def admin_listar_usuarios(
    perfil: PerfilUsuario | None = Query(default=None),
    status_conta: StatusConta | None = Query(default=None),
    busca: str | None = Query(default=None),
    inativos_higiene: bool = Query(
        default=False,
        description="Quando true, filtra contas INATIVA ou sem acesso acima do limiar (90 dias).",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> ListaUsuariosAdminOut:
    return await listar_usuarios_admin(
        db,
        settings=settings,
        perfil=perfil,
        status_conta=status_conta,
        busca=busca,
        apenas_inativas_higiene=inativos_higiene,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/usuarios",
    response_model=UsuarioAdminOut,
    status_code=status.HTTP_201_CREATED,
    summary="Cadastra novo usuário (apenas 3 perfis válidos)",
)
async def admin_criar_usuario(
    payload: UsuarioAdminCreateIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    admin_ator: Usuario = Depends(require_admin_access),
) -> UsuarioAdminOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await criar_usuario_admin(
        db,
        admin_ator=admin_ator,
        payload=payload,
        settings=settings,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.get("/usuarios/{usuario_id}", response_model=UsuarioAdminOut, summary="Detalha uma conta de usuário")
async def admin_obter_usuario(
    usuario_id: UUID,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> UsuarioAdminOut:
    usuario = (await db.execute(select(Usuario).where(Usuario.id == usuario_id))).scalar_one_or_none()
    if usuario is None:
        raise RecursoNaoEncontradoError("Usuário não encontrado.")
    return _serializar_usuario_admin(
        usuario,
        agora=datetime.now(timezone.utc),
        limiar_inatividade_dias=settings.ACCOUNT_INACTIVITY_DAYS_THRESHOLD,
    )


@router.patch("/usuarios/{usuario_id}", response_model=UsuarioAdminOut, summary="Atualiza cadastro de usuário")
async def admin_atualizar_usuario(
    usuario_id: UUID,
    payload: UsuarioAdminUpdateIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    admin_ator: Usuario = Depends(require_admin_access),
) -> UsuarioAdminOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await atualizar_usuario_admin(
        db,
        admin_ator=admin_ator,
        usuario_id=usuario_id,
        payload=payload,
        settings=settings,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.post(
    "/usuarios/{usuario_id}/status",
    response_model=UsuarioAdminOut,
    summary="Bloqueio imediato, inativação ou reativação auditada de conta",
)
async def admin_alterar_status_usuario(
    usuario_id: UUID,
    payload: AlterarStatusContaIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    admin_ator: Usuario = Depends(require_admin_access),
) -> UsuarioAdminOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await alterar_status_conta_admin(
        db,
        admin_ator=admin_ator,
        usuario_id=usuario_id,
        payload=payload,
        settings=settings,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.delete("/usuarios/{usuario_id}", summary="Remove usuário sem vínculos (protege último ADMIN)")
async def admin_remover_usuario(
    usuario_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin_ator: Usuario = Depends(require_admin_access),
) -> dict:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await remover_usuario_admin(
        db,
        admin_ator=admin_ator,
        usuario_id=usuario_id,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.get(
    "/higiene-contas",
    response_model=HigieneContasOut,
    summary="Indicadores de higiene (>2 ADMINs ativos e contas >90 dias sem acesso)",
)
async def admin_higiene_contas(
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HigieneContasOut:
    return await obter_indicadores_higiene_contas(db, settings=settings)


# --- Gestão Dinâmica de Sistemas Espaciais ---


@router.get("/sistemas", response_model=list[SistemaEspacialAdminOut], summary="Lista sistemas espaciais e vínculos")
async def admin_listar_sistemas(db: AsyncSession = Depends(get_db)) -> list[SistemaEspacialAdminOut]:
    return await listar_sistemas_admin(db)


@router.post(
    "/sistemas",
    response_model=SistemaEspacialAdminOut,
    status_code=status.HTTP_201_CREATED,
    summary="Cadastra novo sistema espacial dinamicamente",
)
async def admin_criar_sistema(
    payload: SistemaEspacialCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin_ator: Usuario = Depends(require_admin_access),
) -> SistemaEspacialAdminOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await criar_sistema_admin(
        db,
        admin_ator=admin_ator,
        payload=payload,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.patch(
    "/sistemas/{sistema_id}",
    response_model=SistemaEspacialAdminOut,
    summary="Atualiza parâmetros dinâmicos de um sistema espacial",
)
async def admin_atualizar_sistema(
    sistema_id: UUID,
    payload: SistemaEspacialUpdateIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin_ator: Usuario = Depends(require_admin_access),
) -> SistemaEspacialAdminOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await atualizar_sistema_admin(
        db,
        admin_ator=admin_ator,
        sistema_id=sistema_id,
        payload=payload,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.delete(
    "/sistemas/{sistema_id}",
    response_model=RemocaoSistemaOut,
    summary="Remove sistema sem vínculos ou inativa com segurança se houver cenas/pedidos",
)
async def admin_remover_sistema(
    sistema_id: UUID,
    request: Request,
    inativar_se_vinculado: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    admin_ator: Usuario = Depends(require_admin_access),
) -> RemocaoSistemaOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await remover_ou_inativar_sistema_admin(
        db,
        admin_ator=admin_ator,
        sistema_id=sistema_id,
        inativar_se_vinculado=inativar_se_vinculado,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


# --- Gestão e Reclassificação Segura de Cenas (cog-aberta <-> cog-restrita) ---


@router.get(
    "/cenas",
    response_model=ListaCenasAdminOut,
    summary="Lista cenas de forma sanitizada para governança e reclassificação (sem bbox/COG/tiles)",
)
async def admin_listar_cenas(
    classificacao: ClassificacaoCena | None = Query(default=None),
    sistema_codigo: str | None = Query(default=None),
    busca: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> ListaCenasAdminOut:
    return await listar_cenas_admin(
        db,
        classificacao=classificacao,
        sistema_codigo=sistema_codigo,
        busca=busca,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/cenas/{cena_id}/reclassificar",
    response_model=ReclassificarCenaOut,
    summary="Reclassifica cena ABERTA <-> RESTRITA movendo objeto entre buckets segregados",
)
async def admin_reclassificar_cena(
    cena_id: UUID,
    payload: ReclassificarCenaIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    admin_ator: Usuario = Depends(require_admin_access),
) -> ReclassificarCenaOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    storage = get_storage_service(settings)
    return await reclassificar_cena_admin(
        db,
        admin_ator=admin_ator,
        cena_id=cena_id,
        payload=payload,
        storage=storage,
        settings=settings,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


# --- Auditoria Append-Only, Alertas e Pacote ETIR ---


@router.get("/logs", response_model=ListaLogsAuditoriaOut, summary="Consulta filtrável de logs_auditoria")
async def admin_listar_logs(
    usuario_id: UUID | None = Query(default=None),
    acao: str | None = Query(default=None),
    recurso_tipo: str | None = Query(default=None),
    recurso_id: str | None = Query(default=None),
    decisao: DecisaoAuditoria | None = Query(default=None),
    correlation_id: str | None = Query(default=None),
    inicio_utc: datetime | None = Query(default=None),
    fim_utc: datetime | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> ListaLogsAuditoriaOut:
    return await listar_logs_auditoria(
        db,
        usuario_id=usuario_id,
        acao=acao,
        recurso_tipo=recurso_tipo,
        recurso_id=recurso_id,
        decisao=decisao,
        correlation_id=correlation_id,
        inicio_utc=inicio_utc,
        fim_utc=fim_utc,
        limit=limit,
        offset=offset,
    )


@router.get("/logs/exportar", summary="Exporta logs de auditoria filtrados em JSON ou CSV")
async def admin_exportar_logs(
    request: Request,
    formato: Literal["json", "csv"] = Query(default="json"),
    usuario_id: UUID | None = Query(default=None),
    acao: str | None = Query(default=None),
    recurso_tipo: str | None = Query(default=None),
    recurso_id: str | None = Query(default=None),
    decisao: DecisaoAuditoria | None = Query(default=None),
    correlation_id: str | None = Query(default=None),
    inicio_utc: datetime | None = Query(default=None),
    fim_utc: datetime | None = Query(default=None),
    limit: int = Query(default=1000, ge=1, le=5000),
    db: AsyncSession = Depends(get_db),
    admin_ator: Usuario = Depends(require_admin_access),
) -> Response:
    corr_req_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    conteudo, media_type, nome_arquivo = await exportar_logs_auditoria(
        db,
        admin_ator=admin_ator,
        formato=formato,
        usuario_id=usuario_id,
        acao=acao,
        recurso_tipo=recurso_tipo,
        recurso_id=recurso_id,
        decisao=decisao,
        correlation_id=correlation_id,
        inicio_utc=inicio_utc,
        fim_utc=fim_utc,
        limit=limit,
        correlation_req_id=corr_req_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )
    return Response(
        content=conteudo,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{nome_arquivo}"',
            "Cache-Control": "private, no-store, max-age=0",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/alertas", response_model=ListaAlertasSegurancaOut, summary="Lista alertas de segurança ETIR")
async def admin_listar_alertas(
    severidade: SeveridadeAlerta | None = Query(default=None),
    status_alerta: StatusAlerta | None = Query(default=None, alias="status"),
    categoria_etir: str | None = Query(default=None),
    usuario_id: UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> ListaAlertasSegurancaOut:
    return await listar_alertas_seguranca(
        db,
        severidade=severidade,
        status=status_alerta,
        categoria_etir=categoria_etir,
        usuario_id=usuario_id,
        limit=limit,
        offset=offset,
    )


@router.patch(
    "/alertas/{alerta_id}",
    response_model=AlertaSegurancaOut,
    summary="Atualiza status operacional de um alerta de segurança",
)
async def admin_atualizar_status_alerta(
    alerta_id: UUID,
    payload: AtualizarStatusAlertaIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin_ator: Usuario = Depends(require_admin_access),
) -> AlertaSegurancaOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await atualizar_status_alerta(
        db,
        admin_ator=admin_ator,
        alerta_id=alerta_id,
        payload=payload,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.get(
    "/alertas/{alerta_id}/pacote-etir",
    summary="Exporta PacoteIncidenteETIR com manifesto SHA-256 verificável",
)
async def admin_exportar_pacote_etir(
    alerta_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin_ator: Usuario = Depends(require_admin_access),
) -> JSONResponse:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    pacote = await exportar_pacote_etir(
        db,
        admin_ator=admin_ator,
        alerta_id=alerta_id,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )
    return JSONResponse(
        content=pacote.model_dump(mode="json"),
        headers={
            "X-Content-SHA256": pacote.manifesto_integridade_sha256,
            "Cache-Control": "private, no-store, max-age=0",
            "Content-Disposition": f'attachment; filename="{pacote.alerta.codigo_incidente}_etir.json"',
            "X-Content-Type-Options": "nosniff",
        },
    )


# --- Observabilidade ADMIN ---


@router.get(
    "/health-detalhado",
    response_model=HealthDetalhadoAdminOut,
    summary="Saúde consolidada, contagens, higiene e modos ativos (sem segredos/URIs)",
)
async def admin_health_detalhado(
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HealthDetalhadoAdminOut:
    storage = get_storage_service(settings)
    conector = get_space_connector(settings)
    return await obter_health_detalhado_admin(
        db,
        settings=settings,
        storage=storage,
        conector=conector,
    )
