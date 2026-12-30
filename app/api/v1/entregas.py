"""Rotas do Motor de Entregas Otimizadas SAR/Óptico e staging-deliveries com TTL."""

from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import extrair_contexto_requisicao, get_current_active_user
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.exceptions import ConteudoMaliciosoDetectadoError
from app.models.auditoria import DecisaoAuditoria, SeveridadeAlerta
from app.models.job_entrega import StatusJobEntrega
from app.models.usuario import Usuario
from app.schemas.entrega import (
    CriarJobEntregaIn,
    EstimativaEntregaIn,
    EstimativaEntregaOut,
    JobEntregaOut,
    ListaJobsEntregaPaginadaOut,
)
from app.services.audit_service import (
    registrar_alerta_seguranca,
    registrar_evento_auditoria,
)
from app.services.connectors import get_space_connector
from app.services.entrega_service import (
    autorizar_cena_para_entrega,
    calcular_estimativa_entrega,
    criar_job_entrega,
    executar_download_entrega,
    listar_jobs_entrega,
    obter_job_entrega_autorizado,
)
from app.services.storage_service import get_storage_service

router = APIRouter(prefix="/entregas", tags=["Entregas Otimizadas e Staging"])


@router.post(
    "/estimar",
    response_model=EstimativaEntregaOut,
    summary="Simula tamanho estimado (MB) e economia de banda antes do preparo",
)
async def estimar_entrega(
    payload: EstimativaEntregaIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> EstimativaEntregaOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    cena = await autorizar_cena_para_entrega(
        db,
        usuario=usuario,
        cena_id=payload.cena_stac_id,
        modo_entrega=payload.modo_entrega,
        acao_auditoria="ENTREGA_ESTIMAR",
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )
    try:
        estimativa, _ = calcular_estimativa_entrega(
            cena=cena,
            perfil_entrega=payload.perfil_entrega,
            modo_entrega=payload.modo_entrega,
            polarizacoes_selecionadas=payload.polarizacoes_selecionadas,
            geometria_aoi=payload.geometria_aoi,
        )
    except ConteudoMaliciosoDetectadoError as exc:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="ENTREGA_ESTIMAR",
            recurso_tipo="JOB_ENTREGA",
            recurso_id=str(cena.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes={"categoria_etir": exc.categoria_etir},
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.ALTA,
            categoria_etir=exc.categoria_etir,
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=f"Payload geoespacial malicioso bloqueado em estimativa de entrega ({usuario.email}).",
            logs_relacionados_ids=[log.id],
            evidencias={"cena_id": str(cena.id)},
        )
        await db.commit()
        raise

    return estimativa


@router.post(
    "",
    response_model=JobEntregaOut,
    status_code=status.HTTP_201_CREATED,
    summary="Prepara pacote otimizado (Zona 2 COG ou Zona 3 técnico) em staging-deliveries com TTL",
)
async def solicitar_preparo_entrega(
    payload: CriarJobEntregaIn,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    usuario: Usuario = Depends(get_current_active_user),
) -> JobEntregaOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    storage = get_storage_service(settings)
    conector = get_space_connector(settings)
    return await criar_job_entrega(
        db,
        usuario=usuario,
        payload=payload,
        storage=storage,
        conector=conector,
        settings=settings,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
        background_tasks=background_tasks,
    )


@router.get(
    "",
    response_model=ListaJobsEntregaPaginadaOut,
    summary="Lista jobs de entrega respeitando titularidade e segregação",
)
async def listar_entregas(
    status_job: StatusJobEntrega | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> ListaJobsEntregaPaginadaOut:
    return await listar_jobs_entrega(
        db,
        usuario=usuario,
        status_filtro=status_job,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{job_id}",
    response_model=JobEntregaOut,
    summary="Consulta metadados sanitizados e status de um job de entrega",
)
async def consultar_entrega(
    job_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> JobEntregaOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    job, _ = await obter_job_entrega_autorizado(
        db,
        job_id=job_id,
        usuario=usuario,
        acao_auditoria="ENTREGA_CONSULTAR",
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )
    return JobEntregaOut.de_modelo(job)


@router.get(
    "/{job_id}/download",
    summary="Download retomável (Range/206) com validação TTL (410), SHA-256 e auditoria",
)
async def baixar_entrega(
    job_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    usuario: Usuario = Depends(get_current_active_user),
) -> Response:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    storage = get_storage_service(settings)
    status_http, iterador, headers, content_type = await executar_download_entrega(
        db,
        job_id=job_id,
        usuario=usuario,
        range_header=request.headers.get("Range"),
        storage=storage,
        settings=settings,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )
    return StreamingResponse(
        iterador,
        status_code=status_http,
        media_type=content_type,
        headers=headers,
    )
