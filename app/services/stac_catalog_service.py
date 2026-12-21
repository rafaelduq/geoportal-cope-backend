"""Serviço PostGIS unificado do catálogo STAC com projeção segura e anti-oracle espacial."""

from typing import Any
from uuid import UUID

from geoalchemy2 import functions as geo_func
from shapely.geometry import shape
from sqlalchemy import Float, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload
from sqlalchemy.sql import Select

from app.core.exceptions import RecursoNaoEncontradoError
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, Usuario
from app.schemas.cena_stac import CenaProjetadaOut
from app.schemas.stac import StacCollectionOut, StacSearchIn
from app.services.permissions import projetar_cena_para_usuario


def _montar_condicao_autorizada(usuario: Usuario) -> tuple[PerfilUsuario, EscopoDescobertaRestrita, Any]:
    perfil = PerfilUsuario(usuario.perfil)
    escopo = EscopoDescobertaRestrita(usuario.escopo_descoberta_restrita)
    autorizadas = list(usuario.cenas_restritas_autorizadas_ids or [])

    if perfil == PerfilUsuario.ENGENHEIRO_COPE:
        return perfil, escopo, None
    if perfil == PerfilUsuario.SOLICITANTE:
        condicao = (
            or_(
                CenaStac.classificacao == ClassificacaoCena.ABERTA.value,
                CenaStac.id.in_(autorizadas),
            )
            if autorizadas
            else (CenaStac.classificacao == ClassificacaoCena.ABERTA.value)
        )
        return perfil, escopo, condicao
    # ADMIN nunca recebe desbloqueio nominal via cenas_restritas_autorizadas_ids.
    return perfil, escopo, (CenaStac.classificacao == ClassificacaoCena.ABERTA.value)


def _construir_geometria_busca(filtros: StacSearchIn):
    if filtros.bbox is not None:
        min_lon, min_lat, max_lon, max_lat = filtros.bbox
        return geo_func.ST_MakeEnvelope(min_lon, min_lat, max_lon, max_lat, 4326)
    if filtros.intersects is not None:
        poligono = shape(filtros.intersects)
        return geo_func.ST_GeomFromText(poligono.wkt, 4326)
    return None


def construir_query_busca_cenas(
    usuario: Usuario,
    filtros: StacSearchIn,
) -> Select[tuple[CenaStac]]:
    """Constrói query SQL PostGIS com visibilidade server-side e proteção anti-oracle."""
    perfil, escopo, condicao_autorizada = _montar_condicao_autorizada(usuario)
    clausulas = []

    sistemas_norm = filtros.obter_sistemas_normalizados()
    if sistemas_norm:
        clausulas.append(func.upper(SistemaEspacial.codigo).in_(sistemas_norm))

    tipos_norm = filtros.obter_tipos_sensor_normalizados()
    if tipos_norm:
        clausulas.append(func.upper(SistemaEspacial.tipo_sensor).in_(tipos_norm))

    if filtros.classificacao is not None:
        clausulas.append(CenaStac.classificacao == filtros.classificacao.value)

    if filtros.data_inicio is not None:
        clausulas.append(CenaStac.data_aquisicao >= filtros.data_inicio)

    if filtros.data_fim is not None:
        clausulas.append(CenaStac.data_aquisicao <= filtros.data_fim)

    polarizacoes_norm = filtros.obter_polarizacoes_normalizadas()
    if polarizacoes_norm:
        # Operador && compatível com índice GIN ix_cenas_stac_polarizacoes_gin.
        clausulas.append(CenaStac.polarizacoes_disponiveis.overlap(polarizacoes_norm))

    if filtros.ids:
        clausulas.append(CenaStac.id.in_(filtros.ids))

    # Anti-enumeração: para não-engenheiros, filtros por stac_id e nuvens_pct só
    # avaliam cenas autorizadas, evitando inferência sobre cenas RESTRITA bloqueadas.
    stac_ids_norm = filtros.obter_stac_ids_normalizados()
    if stac_ids_norm:
        pred_stac = CenaStac.stac_id.in_(stac_ids_norm)
        clausulas.append(pred_stac if condicao_autorizada is None else and_(condicao_autorizada, pred_stac))

    if filtros.nuvens_max_pct is not None:
        pred_nuvens = (
            CenaStac.metadados_stac["nuvens_pct"].astext.cast(Float) <= filtros.nuvens_max_pct
        )
        clausulas.append(pred_nuvens if condicao_autorizada is None else and_(condicao_autorizada, pred_nuvens))

    if condicao_autorizada is not None and escopo == EscopoDescobertaRestrita.SILENCIOSO:
        clausulas.append(condicao_autorizada)

    geom_busca = _construir_geometria_busca(filtros)
    if geom_busca is not None:
        if condicao_autorizada is None or escopo == EscopoDescobertaRestrita.SILENCIOSO:
            clausulas.append(geo_func.ST_Intersects(CenaStac.geometria, geom_busca))
        else:
            clausulas.append(
                or_(
                    and_(
                        condicao_autorizada,
                        geo_func.ST_Intersects(CenaStac.geometria, geom_busca),
                    ),
                    and_(
                        ~condicao_autorizada,
                        geo_func.ST_Intersects(CenaStac.envelope_grade_05, geom_busca),
                    ),
                )
            )

    stmt = select(CenaStac).join(SistemaEspacial, CenaStac.sistema_espacial_id == SistemaEspacial.id)
    if clausulas:
        stmt = stmt.where(*clausulas)
    return stmt


async def executar_busca_cenas(
    db: AsyncSession,
    usuario: Usuario,
    filtros: StacSearchIn,
) -> tuple[int, list[CenaProjetadaOut]]:
    """Executa busca paginada no PostGIS e aplica projeção discriminada em profundidade."""
    stmt_base = construir_query_busca_cenas(usuario, filtros)

    stmt_count = select(func.count()).select_from(stmt_base.subquery())
    total = int((await db.execute(stmt_count)).scalar_one())

    stmt_itens = (
        stmt_base.options(joinedload(CenaStac.sistema_espacial))
        .order_by(CenaStac.data_aquisicao.desc(), CenaStac.id.asc())
        .limit(filtros.limit)
        .offset(filtros.offset)
    )
    cenas = (await db.execute(stmt_itens)).unique().scalars().all()

    itens_projetados: list[CenaProjetadaOut] = []
    for cena in cenas:
        projecao = projetar_cena_para_usuario(
            usuario,
            cena,
            sistema_codigo=cena.sistema_espacial.codigo,
            tipo_sensor=cena.sistema_espacial.tipo_sensor,
        )
        if projecao is not None:
            itens_projetados.append(projecao)

    return total, itens_projetados


async def obter_cena_projetada_por_id(
    db: AsyncSession,
    usuario: Usuario,
    cena_id: UUID,
) -> tuple[CenaStac, CenaProjetadaOut]:
    """Busca cena por ID aplicando projeção discriminada (404 indistinguível em SILENCIOSO)."""
    stmt = (
        select(CenaStac)
        .options(joinedload(CenaStac.sistema_espacial))
        .where(CenaStac.id == cena_id)
    )
    cena = (await db.execute(stmt)).unique().scalar_one_or_none()
    if cena is None:
        raise RecursoNaoEncontradoError("Cena não encontrada.")

    projecao = projetar_cena_para_usuario(
        usuario,
        cena,
        sistema_codigo=cena.sistema_espacial.codigo,
        tipo_sensor=cena.sistema_espacial.tipo_sensor,
    )
    if projecao is None:
        raise RecursoNaoEncontradoError("Cena não encontrada.")
    return cena, projecao


async def listar_colecoes_stac(
    db: AsyncSession,
    usuario: Usuario,
) -> list[StacCollectionOut]:
    """Deriva coleções STAC dinamicamente da tabela sistemas_espaciais sem vazar contagem oculta."""
    _, escopo, condicao_autorizada = _montar_condicao_autorizada(usuario)

    stmt_sistemas = select(SistemaEspacial).order_by(SistemaEspacial.codigo.asc())
    sistemas = (await db.execute(stmt_sistemas)).scalars().all()

    stmt_contagem = select(CenaStac.sistema_espacial_id, func.count(CenaStac.id))
    if condicao_autorizada is not None and escopo == EscopoDescobertaRestrita.SILENCIOSO:
        stmt_contagem = stmt_contagem.where(condicao_autorizada)
    stmt_contagem = stmt_contagem.group_by(CenaStac.sistema_espacial_id)

    mapa_contagens = {
        row[0]: int(row[1]) for row in (await db.execute(stmt_contagem)).all()
    }

    return [
        StacCollectionOut(
            id=s.codigo,
            sistema_espacial_id=s.id,
            titulo=s.nome,
            tipo_sensor=s.tipo_sensor,
            operador=s.operador,
            resolucao_espacial_m=s.resolucao_espacial_m,
            polarizacoes_bandas_suportadas=list(s.polarizacoes_bandas_suportadas or []),
            suporta_nova_coleta=bool(s.suporta_nova_coleta),
            ativo=bool(s.ativo),
            quantidade_cenas_visiveis=mapa_contagens.get(s.id, 0),
        )
        for s in sistemas
    ]
