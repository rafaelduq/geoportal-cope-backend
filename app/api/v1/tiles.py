"""Endpoints do gatekeeper/proxy autenticado de tiles XYZ, quicklooks e info raster COG."""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import extrair_contexto_requisicao, get_current_active_user
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.exceptions import (
    CenaRestritaRequerLiberacaoError,
    RecursoNaoEncontradoError,
    SegregacaoAdminError,
)
from app.models.auditoria import DecisaoAuditoria, SeveridadeAlerta
from app.models.cena_stac import CenaStac
from app.models.usuario import Usuario
from app.schemas.cena_stac import OperacaoConteudoCena
from app.services.audit_service import registrar_alerta_seguranca, registrar_evento_auditoria
from app.services.permissions import autorizar_acesso_conteudo_cena
from app.services.storage_service import get_storage_service
from app.services.tile_proxy_service import (
    headers_cache_seguro,
    obter_info_raster,
    obter_quicklook_png,
    obter_tile_png,
)

router = APIRouter(prefix="/tiles", tags=["Proxy Seguro de Tiles/COG"])


async def _carregar_e_autorizar_cena(
    *,
    cena_id: UUID,
    acao_auditoria: str,
    request: Request,
    db: AsyncSession,
    usuario: Usuario,
    detalhes_extra: dict[str, Any] | None = None,
) -> CenaStac:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    cena = (await db.execute(select(CenaStac).where(CenaStac.id == cena_id))).scalar_one_or_none()
    if cena is None:
        await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=acao_auditoria,
            recurso_tipo="TILE_COG",
            recurso_id=str(cena_id),
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo="CENA_INEXISTENTE",
            detalhes=dict(detalhes_extra or {}),
        )
        await db.commit()
        raise RecursoNaoEncontradoError("Cena não encontrada.")

    try:
        autorizar_acesso_conteudo_cena(usuario, cena, OperacaoConteudoCena.VISUALIZAR_TILES)
    except SegregacaoAdminError as exc:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=acao_auditoria,
            recurso_tipo="TILE_COG",
            recurso_id=str(cena.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes=dict(detalhes_extra or {}),
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.ALTA,
            categoria_etir="VIOLACAO_SEGREGACAO_FUNCOES_ADMIN",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Usuário ADMIN ({usuario.email}) tentou acessar {acao_auditoria} "
                f"da cena RESTRITA ({cena.id})."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={"cena_id": str(cena.id), "acao": acao_auditoria},
        )
        await db.commit()
        raise
    except CenaRestritaRequerLiberacaoError as exc:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=acao_auditoria,
            recurso_tipo="TILE_COG",
            recurso_id=str(cena.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes=dict(detalhes_extra or {}),
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.MEDIA,
            categoria_etir="TENTATIVA_TILE_RESTRITO_SEM_LIBERACAO",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Solicitante sem liberação ({usuario.email}) tentou acessar {acao_auditoria} "
                f"da cena RESTRITA ({cena.id})."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={"cena_id": str(cena.id), "acao": acao_auditoria},
        )
        await db.commit()
        raise
    except RecursoNaoEncontradoError as exc:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=acao_auditoria,
            recurso_tipo="TILE_COG",
            recurso_id=str(cena.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes=dict(detalhes_extra or {}),
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.MEDIA,
            categoria_etir="TENTATIVA_ACESSO_DIRETO_CENA_OCULTA",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Tentativa direta de acesso a {acao_auditoria} de cena RESTRITA "
                f"oculta sem autorização nominal por {usuario.email}."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={"cena_id": str(cena.id), "acao": acao_auditoria},
        )
        await db.commit()
        raise

    return cena


@router.get(
    "/{cena_id}/quicklook.png",
    summary="Entrega quicklook PNG autenticado da cena (sem expor bucket/URL interna)",
)
async def obter_quicklook(
    cena_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    usuario: Usuario = Depends(get_current_active_user),
) -> Response:
    cena = await _carregar_e_autorizar_cena(
        cena_id=cena_id,
        acao_auditoria="TILE_QUICKLOOK",
        request=request,
        db=db,
        usuario=usuario,
    )
    storage = get_storage_service(settings)
    conteudo = await obter_quicklook_png(cena=cena, storage=storage, settings=settings)

    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="TILE_QUICKLOOK",
        recurso_tipo="TILE_COG",
        recurso_id=str(cena.id),
        classificacao_recurso=cena.classificacao,
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="AUTORIZADO_RBAC_ABAC",
    )
    await db.commit()

    return Response(
        content=conteudo,
        media_type="image/png",
        headers=headers_cache_seguro(cena.classificacao),
    )


@router.get(
    "/{cena_id}/info",
    summary="Metadados raster sanitizados da cena autorizada",
)
async def obter_info(
    cena_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    usuario: Usuario = Depends(get_current_active_user),
) -> dict[str, Any]:
    cena = await _carregar_e_autorizar_cena(
        cena_id=cena_id,
        acao_auditoria="TILE_INFO",
        request=request,
        db=db,
        usuario=usuario,
    )
    storage = get_storage_service(settings)
    info = await obter_info_raster(cena=cena, storage=storage, settings=settings)

    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="TILE_INFO",
        recurso_tipo="TILE_COG",
        recurso_id=str(cena.id),
        classificacao_recurso=cena.classificacao,
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="AUTORIZADO_RBAC_ABAC",
    )
    await db.commit()
    return info


@router.get(
    "/{cena_id}/{z}/{x}/{y}.png",
    summary="Proxy autenticado de tile XYZ PNG via TiTiler interno",
)
async def obter_tile(
    cena_id: UUID,
    z: int,
    x: int,
    y: int,
    request: Request,
    bidx: str | None = Query(default=None, description="Índices de banda (ex.: 1 ou 1,2,3)"),
    rescale: str | None = Query(default=None, description="Faixa de contraste (ex.: 0,255)"),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    usuario: Usuario = Depends(get_current_active_user),
) -> Response:
    cena = await _carregar_e_autorizar_cena(
        cena_id=cena_id,
        acao_auditoria="TILE_XYZ",
        request=request,
        db=db,
        usuario=usuario,
        detalhes_extra={"z": z, "x": x, "y": y},
    )
    storage = get_storage_service(settings)
    iterador = await obter_tile_png(
        cena=cena,
        z=z,
        x=x,
        y=y,
        bidx=bidx,
        rescale=rescale,
        storage=storage,
        settings=settings,
    )

    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="TILE_XYZ",
        recurso_tipo="TILE_COG",
        recurso_id=str(cena.id),
        classificacao_recurso=cena.classificacao,
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="AUTORIZADO_RBAC_ABAC",
        detalhes={"z": z, "x": x, "y": y},
    )
    await db.commit()

    return StreamingResponse(
        iterador,
        media_type="image/png",
        headers=headers_cache_seguro(cena.classificacao),
    )
