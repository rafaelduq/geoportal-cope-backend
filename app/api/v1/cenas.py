"""Endpoints de catálogo de cenas STAC com projeção segura e anti-oracle espacial."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import extrair_contexto_requisicao, get_current_active_user
from app.core.database import get_db
from app.core.exceptions import (
    CenaRestritaRequerLiberacaoError,
    RecursoNaoEncontradoError,
    RequisicaoInvalidaError,
    SegregacaoAdminError,
)
from app.models.auditoria import DecisaoAuditoria, SeveridadeAlerta
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.usuario import Usuario
from app.schemas.cena_stac import (
    AutorizacaoConteudoOut,
    CenaProjetadaOut,
    ListaCenasPaginadaOut,
    SolicitacaoAcessoConteudoIn,
)
from app.schemas.stac import StacSearchIn
from app.services.audit_service import registrar_alerta_seguranca, registrar_evento_auditoria
from app.services.permissions import autorizar_acesso_conteudo_cena
from app.services.stac_catalog_service import (
    executar_busca_cenas,
    obter_cena_projetada_por_id,
)

router = APIRouter(prefix="/cenas", tags=["Cenas STAC"])


def _parsear_bbox(bbox_str: str) -> list[float]:
    partes = [p.strip() for p in bbox_str.split(",")]
    if len(partes) != 4:
        raise RequisicaoInvalidaError("Parâmetro bbox deve conter 4 valores: min_lon,min_lat,max_lon,max_lat.")
    try:
        valores = [float(p) for p in partes]
    except ValueError as exc:
        raise RequisicaoInvalidaError("Parâmetro bbox contém valores numéricos inválidos.") from exc
    return valores


@router.get(
    "",
    response_model=ListaCenasPaginadaOut,
    summary="Busca cenas STAC aplicando ocultação absoluta (zero-leak) de cenas RESTRITA não autorizadas",
)
async def listar_cenas(
    request: Request,
    bbox: str | None = Query(default=None, description="min_lon,min_lat,max_lon,max_lat (WGS84)"),
    sistema_codigo: str | None = Query(default=None),
    tipo_sensor: str | None = Query(default=None),
    classificacao: ClassificacaoCena | None = Query(default=None),
    data_inicio: datetime | None = Query(default=None),
    data_fim: datetime | None = Query(default=None),
    polarizacao: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> ListaCenasPaginadaOut:
    filtros = StacSearchIn(
        bbox=_parsear_bbox(bbox) if bbox else None,
        sistemas_codigos=[sistema_codigo] if sistema_codigo else None,
        tipos_sensor=[tipo_sensor] if tipo_sensor else None,
        classificacao=classificacao,
        data_inicio=data_inicio,
        data_fim=data_fim,
        polarizacoes=[polarizacao] if polarizacao else None,
        limit=limit,
        offset=offset,
    )
    total, itens_projetados = await executar_busca_cenas(db, usuario, filtros)

    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="CATALOGO_LISTAR_CENAS",
        recurso_tipo="CATALOGO_STAC",
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="CONSULTA_PROJETADA",
        detalhes={
            "filtro_bbox": bbox,
            "filtro_sistema": sistema_codigo,
            "total_visivel": total,
            "retornadas": len(itens_projetados),
        },
    )
    await db.commit()

    return ListaCenasPaginadaOut(
        total=total,
        limit=limit,
        offset=offset,
        itens=itens_projetados,
    )


@router.get(
    "/{cena_id}",
    response_model=CenaProjetadaOut,
    summary="Obtém metadados projetados de uma cena STAC (404 se RESTRITA não autorizada ou ADMIN)",
)
async def obter_cena(
    cena_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> CenaProjetadaOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    try:
        cena, projecao = await obter_cena_projetada_por_id(db, usuario, cena_id)
    except RecursoNaoEncontradoError:
        await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="CATALOGO_OBTER_CENA",
            recurso_tipo="CENA_STAC",
            recurso_id=str(cena_id),
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo="RECURSO_NAO_ENCONTRADO",
        )
        await db.commit()
        raise

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="CATALOGO_OBTER_CENA",
        recurso_tipo="CENA_STAC",
        recurso_id=str(cena.id),
        classificacao_recurso=cena.classificacao,
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo=projecao.tipo_projecao,
    )
    await db.commit()
    return projecao


@router.post(
    "/{cena_id}/autorizar-conteudo",
    response_model=AutorizacaoConteudoOut,
    summary="Valida autorização server-side para download, recorte ou visualização de tiles",
)
async def autorizar_conteudo_cena(
    cena_id: UUID,
    body: SolicitacaoAcessoConteudoIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> AutorizacaoConteudoOut:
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
            acao=f"CONTEUDO_{body.operacao.value}",
            recurso_tipo="CENA_STAC",
            recurso_id=str(cena_id),
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo="CENA_INEXISTENTE",
        )
        await db.commit()
        raise RecursoNaoEncontradoError("Cena não encontrada.")

    try:
        autorizar_acesso_conteudo_cena(usuario, cena, body.operacao)
    except SegregacaoAdminError as exc:
        log = await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=f"CONTEUDO_{body.operacao.value}",
            recurso_tipo="CENA_STAC",
            recurso_id=str(cena.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes={"operacao": body.operacao.value},
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.ALTA,
            categoria_etir="VIOLACAO_SEGREGACAO_FUNCOES_ADMIN",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Usuário ADMIN ({usuario.email}) tentou executar {body.operacao.value} "
                f"sobre cena RESTRITA ({cena.id})."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={"cena_id": str(cena.id), "operacao": body.operacao.value},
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
            acao=f"CONTEUDO_{body.operacao.value}",
            recurso_tipo="CENA_STAC",
            recurso_id=str(cena.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes={"operacao": body.operacao.value},
        )
        await registrar_alerta_seguranca(
            db,
            severidade=SeveridadeAlerta.MEDIA,
            categoria_etir="TENTATIVA_ACESSO_DIRETO_CENA_OCULTA",
            usuario_id=usuario.id,
            ip_origem=ip_origem,
            resumo_ptbr=(
                f"Tentativa direta de acesso a {body.operacao.value} de cena RESTRITA "
                f"oculta sem autorização nominal por {usuario.email}."
            ),
            logs_relacionados_ids=[log.id],
            evidencias={"cena_id": str(cena.id), "operacao": body.operacao.value},
        )
        await db.commit()
        raise
    except CenaRestritaRequerLiberacaoError as exc:
        await registrar_evento_auditoria(
            db,
            correlation_id=correlation_id,
            usuario_id=usuario.id,
            perfil_snapshot=usuario.perfil,
            status_conta_snapshot=usuario.status_conta,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=f"CONTEUDO_{body.operacao.value}",
            recurso_tipo="CENA_STAC",
            recurso_id=str(cena.id),
            classificacao_recurso=cena.classificacao,
            decisao=DecisaoAuditoria.NEGADO,
            motivo_codigo=exc.codigo_erro,
            detalhes={"operacao": body.operacao.value},
        )
        await db.commit()
        raise

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao=f"CONTEUDO_{body.operacao.value}",
        recurso_tipo="CENA_STAC",
        recurso_id=str(cena.id),
        classificacao_recurso=cena.classificacao,
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="AUTORIZADO_RBAC_ABAC",
        detalhes={"operacao": body.operacao.value},
    )
    await db.commit()

    return AutorizacaoConteudoOut(
        cena_id=cena.id,
        operacao=body.operacao,
        classificacao=ClassificacaoCena(cena.classificacao),
        cog_bucket=cena.cog_bucket,
        cog_key=cena.cog_key,
        mensagem="Acesso autorizado pelo motor de segurança do servidor.",
    )
