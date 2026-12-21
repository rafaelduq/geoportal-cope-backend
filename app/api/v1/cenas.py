"""Endpoints de catálogo de cenas STAC com projeção segura e anti-oracle espacial."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from geoalchemy2 import functions as geo_func
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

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
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, Usuario
from app.schemas.cena_stac import (
    AutorizacaoConteudoOut,
    ListaCenasPaginadaOut,
    SolicitacaoAcessoConteudoIn,
)
from app.services.audit_service import registrar_alerta_seguranca, registrar_evento_auditoria
from app.services.permissions import (
    autorizar_acesso_conteudo_cena,
    projetar_cena_para_usuario,
)

router = APIRouter(prefix="/cenas", tags=["Cenas STAC"])


def _parsear_bbox(bbox_str: str) -> tuple[float, float, float, float]:
    partes = [p.strip() for p in bbox_str.split(",")]
    if len(partes) != 4:
        raise RequisicaoInvalidaError("Parâmetro bbox deve conter 4 valores: min_lon,min_lat,max_lon,max_lat.")
    try:
        min_lon, min_lat, max_lon, max_lat = (float(p) for p in partes)
    except ValueError as exc:
        raise RequisicaoInvalidaError("Parâmetro bbox contém valores numéricos inválidos.") from exc
    if min_lon > max_lon or min_lat > max_lat:
        raise RequisicaoInvalidaError("Parâmetro bbox inválido: mínimos maiores que máximos.")
    if min_lon < -180.0 or max_lon > 180.0 or min_lat < -90.0 or max_lat > 90.0:
        raise RequisicaoInvalidaError("Parâmetro bbox fora dos limites geográficos WGS84.")
    return min_lon, min_lat, max_lon, max_lat


@router.get(
    "",
    response_model=ListaCenasPaginadaOut,
    summary="Busca cenas STAC aplicando projeção discriminada e filtro anti-oracle",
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
    perfil = PerfilUsuario(usuario.perfil)
    escopo = EscopoDescobertaRestrita(usuario.escopo_descoberta_restrita)
    autorizadas = list(usuario.cenas_restritas_autorizadas_ids or [])

    filtros = []

    if sistema_codigo:
        filtros.append(func.upper(SistemaEspacial.codigo) == sistema_codigo.strip().upper())
    if tipo_sensor:
        filtros.append(func.upper(SistemaEspacial.tipo_sensor) == tipo_sensor.strip().upper())
    if classificacao is not None:
        filtros.append(CenaStac.classificacao == classificacao.value)
    if data_inicio is not None:
        filtros.append(CenaStac.data_aquisicao >= data_inicio)
    if data_fim is not None:
        filtros.append(CenaStac.data_aquisicao <= data_fim)
    if polarizacao:
        filtros.append(CenaStac.polarizacoes_disponiveis.any(polarizacao.strip().upper()))

    # Visibilidade server-side na query SQL para paginação exata sem vazar contagem em SILENCIOSO.
    if perfil == PerfilUsuario.ENGENHEIRO_COPE:
        condicao_autorizada = None
    elif perfil == PerfilUsuario.SOLICITANTE:
        condicao_autorizada = (
            or_(
                CenaStac.classificacao == ClassificacaoCena.ABERTA.value,
                CenaStac.id.in_(autorizadas),
            )
            if autorizadas
            else (CenaStac.classificacao == ClassificacaoCena.ABERTA.value)
        )
        if escopo == EscopoDescobertaRestrita.SILENCIOSO:
            filtros.append(condicao_autorizada)
    else:
        # ADMIN nunca recebe desbloqueio nominal via cenas_restritas_autorizadas_ids.
        condicao_autorizada = CenaStac.classificacao == ClassificacaoCena.ABERTA.value
        if escopo == EscopoDescobertaRestrita.SILENCIOSO:
            filtros.append(condicao_autorizada)

    # Filtro espacial anti-oracle: em DESCOBERTA_LIBERACAO, cenas RESTRITA não autorizadas
    # testam interseção apenas contra envelope_grade_05, nunca contra a geometria real.
    if bbox:
        min_lon, min_lat, max_lon, max_lat = _parsear_bbox(bbox)
        envelope_query = geo_func.ST_MakeEnvelope(min_lon, min_lat, max_lon, max_lat, 4326)
        if perfil == PerfilUsuario.ENGENHEIRO_COPE or escopo == EscopoDescobertaRestrita.SILENCIOSO:
            filtros.append(geo_func.ST_Intersects(CenaStac.geometria, envelope_query))
        else:
            filtros.append(
                or_(
                    and_(
                        condicao_autorizada,
                        geo_func.ST_Intersects(CenaStac.geometria, envelope_query),
                    ),
                    and_(
                        ~condicao_autorizada,
                        geo_func.ST_Intersects(CenaStac.envelope_grade_05, envelope_query),
                    ),
                )
            )

    stmt_base = select(CenaStac).join(SistemaEspacial, CenaStac.sistema_espacial_id == SistemaEspacial.id)
    if filtros:
        stmt_base = stmt_base.where(*filtros)

    stmt_count = select(func.count()).select_from(stmt_base.subquery())
    total = int((await db.execute(stmt_count)).scalar_one())

    stmt_itens = (
        stmt_base.options(joinedload(CenaStac.sistema_espacial))
        .order_by(CenaStac.data_aquisicao.desc(), CenaStac.id.asc())
        .limit(limit)
        .offset(offset)
    )
    cenas = (await db.execute(stmt_itens)).unique().scalars().all()

    # Defesa em profundidade: toda cena passa novamente pelo motor puro permissions.py.
    itens_projetados = []
    for cena in cenas:
        projecao = projetar_cena_para_usuario(
            usuario,
            cena,
            sistema_codigo=cena.sistema_espacial.codigo,
            tipo_sensor=cena.sistema_espacial.tipo_sensor,
        )
        if projecao is not None:
            itens_projetados.append(projecao)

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
    except (RecursoNaoEncontradoError, CenaRestritaRequerLiberacaoError) as exc:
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
