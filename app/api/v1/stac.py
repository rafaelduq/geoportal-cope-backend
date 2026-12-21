"""Endpoints STAC (busca espacial multifacetada e coleções dinâmicas)."""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import extrair_contexto_requisicao, get_current_active_user
from app.core.database import get_db
from app.models.auditoria import DecisaoAuditoria
from app.models.usuario import Usuario
from app.schemas.stac import (
    StacCollectionOut,
    StacSearchContextOut,
    StacSearchIn,
    StacSearchOut,
)
from app.services.audit_service import registrar_evento_auditoria
from app.services.stac_catalog_service import (
    executar_busca_cenas,
    listar_colecoes_stac,
)

router = APIRouter(prefix="/stac", tags=["Catálogo STAC"])


@router.post(
    "/search",
    response_model=StacSearchOut,
    summary="Busca espacial multifacetada STAC com anti-oracle e projeção discriminada",
)
async def buscar_stac(
    body: StacSearchIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> StacSearchOut:
    total, itens = await executar_busca_cenas(db, usuario, body)

    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="STAC_SEARCH",
        recurso_tipo="CATALOGO_STAC",
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="CONSULTA_PROJETADA",
        detalhes={
            "tem_bbox": body.bbox is not None,
            "tem_intersects": body.intersects is not None,
            "sistemas": body.obter_sistemas_normalizados(),
            "total_visivel": total,
            "retornadas": len(itens),
        },
    )
    await db.commit()

    return StacSearchOut(
        total=total,
        limit=body.limit,
        offset=body.offset,
        context=StacSearchContextOut(
            returned=len(itens),
            matched=total,
            limit=body.limit,
            offset=body.offset,
        ),
        itens=itens,
    )


@router.get(
    "/collections",
    response_model=list[StacCollectionOut],
    summary="Lista coleções STAC derivadas dinamicamente de sistemas_espaciais",
)
async def listar_colecoes(
    request: Request,
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> list[StacCollectionOut]:
    colecoes = await listar_colecoes_stac(db, usuario)
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="STAC_LISTAR_COLECOES",
        recurso_tipo="CATALOGO_STAC",
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="CONSULTA_COLECOES",
        detalhes={"quantidade_colecoes": len(colecoes)},
    )
    await db.commit()
    return colecoes
