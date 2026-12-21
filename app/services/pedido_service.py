"""Serviço de pedidos STAPI, antiduplicidade espacial segura e isolamento estrito."""

from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from geoalchemy2 import functions as geo_func
from geoalchemy2.shape import from_shape
from shapely.geometry import shape
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.exceptions import (
    CenaRestritaRequerLiberacaoError,
    RecursoNaoEncontradoError,
    RequisicaoInvalidaError,
    SegregacaoAdminError,
)
from app.models.auditoria import DecisaoAuditoria
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.pedido_imageamento import (
    ModalidadePedido,
    PedidoImageamento,
    StatusPedido,
    mapear_status_para_stapi,
)
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, Usuario
from app.schemas.cena_stac import CenaCompletaOut, CenaRestritaDescobertaOut
from app.schemas.pedido_imageamento import (
    CriarPedidoIn,
    ListaPedidosEngenheiroPaginadaOut,
    ListaPedidosSolicitantePaginadaOut,
    PedidoImageamentoEngenheiroOut,
    PedidoImageamentoSolicitanteOut,
    VerificarAcervoIn,
    VerificarAcervoOut,
)
from app.schemas.stac import StacSearchIn
from app.services.audit_service import registrar_evento_auditoria
from app.services.geo_sanitizer import sanitizar_objeto_geojson
from app.services.permissions import projetar_cena_para_usuario, validar_conta_ativa
from app.services.stac_catalog_service import construir_query_busca_cenas


def _id_cena_autorizado_para_usuario(usuario: Usuario, cena_id: UUID) -> bool:
    autorizadas = getattr(usuario, "cenas_restritas_autorizadas_ids", None) or ()
    return cena_id in {UUID(str(item)) for item in autorizadas}


async def _registrar_negacao_pedido(
    db: AsyncSession,
    *,
    correlation_id: str,
    usuario: Usuario,
    ip_origem: str,
    user_agent: str,
    acao: str,
    recurso_tipo: str,
    recurso_id: str | None,
    motivo_codigo: str,
    classificacao_recurso: str | None = None,
    detalhes: dict[str, Any] | None = None,
) -> None:
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao=acao,
        recurso_tipo=recurso_tipo,
        recurso_id=recurso_id,
        classificacao_recurso=classificacao_recurso,
        decisao=DecisaoAuditoria.NEGADO,
        motivo_codigo=motivo_codigo,
        detalhes=dict(detalhes or {}),
    )
    await db.commit()


def construir_query_cobertura_oculta(
    usuario: Usuario,
    geometria_geojson: dict[str, Any],
):
    """Constrói query PostGIS interna para detectar cenas RESTRITA ocultas sobre a AOI."""
    poligono = shape(geometria_geojson)
    geom_wkt = geo_func.ST_GeomFromText(poligono.wkt, 4326)
    autorizadas = [UUID(str(item)) for item in (usuario.cenas_restritas_autorizadas_ids or ())]

    stmt = select(CenaStac).where(
        CenaStac.classificacao == ClassificacaoCena.RESTRITA.value,
        geo_func.ST_Intersects(CenaStac.geometria, geom_wkt),
    )
    if autorizadas:
        stmt = stmt.where(~CenaStac.id.in_(autorizadas))
    return stmt.order_by(CenaStac.data_aquisicao.desc())


async def detectar_cenas_restritas_ocultas_postgis(
    db: AsyncSession,
    usuario: Usuario,
    geometria_geojson: dict[str, Any],
) -> list[CenaStac]:
    """Detecta internamente cenas RESTRITA ocultas para sinalização exclusiva ao COPE."""
    if usuario.perfil == PerfilUsuario.ENGENHEIRO_COPE.value:
        return []
    stmt = construir_query_cobertura_oculta(usuario, geometria_geojson)
    return list((await db.execute(stmt)).scalars().all())


async def verificar_acervo_para_pedido(
    db: AsyncSession,
    usuario: Usuario,
    payload: VerificarAcervoIn,
    *,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> VerificarAcervoOut:
    """Executa pré-verificação espacial anti-oracle para recomendar modalidade de pedido."""
    validar_conta_ativa(usuario)
    aoi_sanitizada = sanitizar_objeto_geojson(payload.geometria_aoi)

    filtros = StacSearchIn(
        intersects=aoi_sanitizada.geometria,
        sistemas_codigos=[payload.sistema_codigo] if payload.sistema_codigo else None,
        tipos_sensor=[payload.tipo_sensor] if payload.tipo_sensor else None,
        polarizacoes=payload.polarizacoes,
        data_inicio=payload.janela_inicio,
        data_fim=payload.janela_fim,
        limit=20,
        offset=0,
    )
    stmt = construir_query_busca_cenas(usuario, filtros)
    if payload.sistema_espacial_id is not None:
        stmt = stmt.where(CenaStac.sistema_espacial_id == payload.sistema_espacial_id)

    stmt = (
        stmt.options(joinedload(CenaStac.sistema_espacial))
        .order_by(CenaStac.data_aquisicao.desc(), CenaStac.id.asc())
        .limit(20)
    )
    cenas = (await db.execute(stmt)).unique().scalars().all()

    cenas_acessiveis: list[CenaCompletaOut] = []
    cenas_restritas_descoberta: list[CenaRestritaDescobertaOut] = []

    for cena in cenas:
        projecao = projetar_cena_para_usuario(
            usuario,
            cena,
            sistema_codigo=cena.sistema_espacial.codigo,
            tipo_sensor=cena.sistema_espacial.tipo_sensor,
        )
        if isinstance(projecao, CenaCompletaOut):
            cenas_acessiveis.append(projecao)
        elif isinstance(projecao, CenaRestritaDescobertaOut):
            cenas_restritas_descoberta.append(projecao)

    if cenas_acessiveis:
        modalidade_recomendada = ModalidadePedido.ATENDIMENTO_ACERVO
        mensagem = (
            "Foram localizadas cenas acessíveis no acervo cobrindo a AOI informada. "
            "Recomenda-se abrir pedido na modalidade ATENDIMENTO_ACERVO."
        )
    elif cenas_restritas_descoberta:
        modalidade_recomendada = ModalidadePedido.LIBERACAO_ACESSO
        mensagem = (
            "Há cobertura regional aproximada (grade 0,5°) de acervo restrito na área informada. "
            "Recomenda-se solicitar LIBERACAO_ACESSO."
        )
    else:
        modalidade_recomendada = ModalidadePedido.NOVA_COLETA
        mensagem = (
            "Nenhuma cena compatível encontrada no acervo disponível. "
            "Recomenda-se abrir solicitação de NOVA_COLETA."
        )

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="PEDIDO_VERIFICAR_ACERVO",
        recurso_tipo="CATALOGO_STAC",
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo=modalidade_recomendada.value,
        detalhes={
            "area_km2_aprox": aoi_sanitizada.area_km2_aprox,
            "qtd_acessiveis": len(cenas_acessiveis),
            "qtd_descoberta_05": len(cenas_restritas_descoberta),
        },
    )
    await db.commit()

    return VerificarAcervoOut(
        modalidade_recomendada=modalidade_recomendada,
        aoi_sanitizada=aoi_sanitizada,
        cenas_acessiveis=cenas_acessiveis,
        cenas_restritas_descoberta=cenas_restritas_descoberta,
        mensagem_ptbr=mensagem,
    )


async def criar_pedido_imageamento(
    db: AsyncSession,
    usuario: Usuario,
    payload: CriarPedidoIn,
    *,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> PedidoImageamentoSolicitanteOut | PedidoImageamentoEngenheiroOut:
    """Cria pedido STAPI validando modalidade, cobertura silenciosa e anti-enumeração."""
    validar_conta_ativa(usuario)

    if usuario.perfil == PerfilUsuario.ADMIN.value:
        await _registrar_negacao_pedido(
            db,
            correlation_id=correlation_id,
            usuario=usuario,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="PEDIDO_CRIAR",
            recurso_tipo="PEDIDO_IMAGEAMENTO",
            recurso_id=None,
            motivo_codigo="VIOLACAO_SEGREGACAO_ADMIN",
            detalhes={"modalidade": payload.modalidade.value},
        )
        raise SegregacaoAdminError(
            "Operação bloqueada por segregação de funções: o perfil ADMIN não pode abrir pedidos de imageamento."
        )

    agora = datetime.now(timezone.utc)
    protocolo = f"COPE-{agora.year}-{uuid4().hex[:8].upper()}"
    orgao = payload.orgao_demandante or usuario.organizacao

    sistema_espacial_id = payload.sistema_espacial_id
    cena_stac_id = payload.cena_stac_id
    geometria_db = None
    bbox_aoi: list[float] | None = None
    possui_cobertura_oculta = False
    cenas_ocultas_ids: list[str] = []

    if payload.geometria_aoi is not None:
        aoi_sanitizada = sanitizar_objeto_geojson(payload.geometria_aoi)
        geometria_db = from_shape(shape(aoi_sanitizada.geometria), srid=4326)
        bbox_aoi = aoi_sanitizada.bbox

    if payload.modalidade == ModalidadePedido.ATENDIMENTO_ACERVO:
        assert payload.cena_stac_id is not None
        cena = (
            await db.execute(select(CenaStac).where(CenaStac.id == payload.cena_stac_id))
        ).scalar_one_or_none()
        if cena is None:
            await _registrar_negacao_pedido(
                db,
                correlation_id=correlation_id,
                usuario=usuario,
                ip_origem=ip_origem,
                user_agent=user_agent,
                acao="PEDIDO_CRIAR",
                recurso_tipo="CENA_STAC",
                recurso_id=str(payload.cena_stac_id),
                motivo_codigo="RECURSO_NAO_ENCONTRADO",
                detalhes={"modalidade": payload.modalidade.value},
            )
            raise RecursoNaoEncontradoError("Cena não encontrada.")

        if cena.classificacao == ClassificacaoCena.RESTRITA.value:
            autorizado = usuario.perfil == PerfilUsuario.ENGENHEIRO_COPE.value or (
                usuario.perfil == PerfilUsuario.SOLICITANTE.value
                and _id_cena_autorizado_para_usuario(usuario, cena.id)
            )
            if not autorizado:
                if usuario.escopo_descoberta_restrita == EscopoDescobertaRestrita.SILENCIOSO.value:
                    await _registrar_negacao_pedido(
                        db,
                        correlation_id=correlation_id,
                        usuario=usuario,
                        ip_origem=ip_origem,
                        user_agent=user_agent,
                        acao="PEDIDO_CRIAR",
                        recurso_tipo="CENA_STAC",
                        recurso_id=str(cena.id),
                        classificacao_recurso=cena.classificacao,
                        motivo_codigo="RECURSO_NAO_ENCONTRADO",
                        detalhes={"modalidade": payload.modalidade.value},
                    )
                    raise RecursoNaoEncontradoError("Cena não encontrada.")
                await _registrar_negacao_pedido(
                    db,
                    correlation_id=correlation_id,
                    usuario=usuario,
                    ip_origem=ip_origem,
                    user_agent=user_agent,
                    acao="PEDIDO_CRIAR",
                    recurso_tipo="CENA_STAC",
                    recurso_id=str(cena.id),
                    classificacao_recurso=cena.classificacao,
                    motivo_codigo="LIBERACAO_ACESSO_OBRIGATORIA",
                    detalhes={"modalidade": payload.modalidade.value},
                )
                raise CenaRestritaRequerLiberacaoError()

        sistema_espacial_id = cena.sistema_espacial_id
        status_inicial = StatusPedido.SOLICITADO
        observacao_inicial = "Pedido de atendimento pelo acervo registrado."

    elif payload.modalidade == ModalidadePedido.LIBERACAO_ACESSO:
        assert payload.cena_stac_id is not None
        cena = (
            await db.execute(select(CenaStac).where(CenaStac.id == payload.cena_stac_id))
        ).scalar_one_or_none()
        if cena is None:
            await _registrar_negacao_pedido(
                db,
                correlation_id=correlation_id,
                usuario=usuario,
                ip_origem=ip_origem,
                user_agent=user_agent,
                acao="PEDIDO_CRIAR",
                recurso_tipo="CENA_STAC",
                recurso_id=str(payload.cena_stac_id),
                motivo_codigo="RECURSO_NAO_ENCONTRADO",
                detalhes={"modalidade": payload.modalidade.value},
            )
            raise RecursoNaoEncontradoError("Cena não encontrada.")

        if (
            cena.classificacao == ClassificacaoCena.RESTRITA.value
            and usuario.perfil == PerfilUsuario.SOLICITANTE.value
            and usuario.escopo_descoberta_restrita == EscopoDescobertaRestrita.SILENCIOSO.value
            and not _id_cena_autorizado_para_usuario(usuario, cena.id)
        ):
            await _registrar_negacao_pedido(
                db,
                correlation_id=correlation_id,
                usuario=usuario,
                ip_origem=ip_origem,
                user_agent=user_agent,
                acao="PEDIDO_CRIAR",
                recurso_tipo="CENA_STAC",
                recurso_id=str(cena.id),
                classificacao_recurso=cena.classificacao,
                motivo_codigo="RECURSO_NAO_ENCONTRADO",
                detalhes={"modalidade": payload.modalidade.value},
            )
            raise RecursoNaoEncontradoError("Cena não encontrada.")

        if cena.classificacao != ClassificacaoCena.RESTRITA.value:
            await _registrar_negacao_pedido(
                db,
                correlation_id=correlation_id,
                usuario=usuario,
                ip_origem=ip_origem,
                user_agent=user_agent,
                acao="PEDIDO_CRIAR",
                recurso_tipo="CENA_STAC",
                recurso_id=str(cena.id),
                classificacao_recurso=cena.classificacao,
                motivo_codigo="CENA_ABERTA_NAO_REQUER_LIBERACAO",
                detalhes={"modalidade": payload.modalidade.value},
            )
            raise RequisicaoInvalidaError(
                "A cena informada possui classificação ABERTA e não requer liberação de acesso."
            )

        sistema_espacial_id = cena.sistema_espacial_id
        status_inicial = StatusPedido.AGUARDANDO_LIBERACAO
        observacao_inicial = "Solicitação de liberação de acesso encaminhada à fila do COPE."

    else:
        assert payload.sistema_espacial_id is not None
        assert payload.geometria_aoi is not None
        sistema = (
            await db.execute(
                select(SistemaEspacial).where(SistemaEspacial.id == payload.sistema_espacial_id)
            )
        ).scalar_one_or_none()
        if sistema is None:
            await _registrar_negacao_pedido(
                db,
                correlation_id=correlation_id,
                usuario=usuario,
                ip_origem=ip_origem,
                user_agent=user_agent,
                acao="PEDIDO_CRIAR",
                recurso_tipo="SISTEMA_ESPACIAL",
                recurso_id=str(payload.sistema_espacial_id),
                motivo_codigo="SISTEMA_NAO_ENCONTRADO",
                detalhes={"modalidade": payload.modalidade.value},
            )
            raise RecursoNaoEncontradoError("Sistema espacial não encontrado.")

        if not sistema.ativo or not sistema.suporta_nova_coleta:
            await _registrar_negacao_pedido(
                db,
                correlation_id=correlation_id,
                usuario=usuario,
                ip_origem=ip_origem,
                user_agent=user_agent,
                acao="PEDIDO_CRIAR",
                recurso_tipo="SISTEMA_ESPACIAL",
                recurso_id=str(sistema.id),
                motivo_codigo="SISTEMA_INDISPONIVEL_NOVA_COLETA",
                detalhes={"modalidade": payload.modalidade.value},
            )
            raise RequisicaoInvalidaError(
                "O sistema espacial informado está inativo ou não suporta novas coletas."
            )

        cenas_ocultas = await detectar_cenas_restritas_ocultas_postgis(
            db,
            usuario,
            payload.geometria_aoi,
        )
        if cenas_ocultas:
            possui_cobertura_oculta = True
            cenas_ocultas_ids = [str(c.stac_id) for c in cenas_ocultas[:5]]

        status_inicial = StatusPedido.SOLICITADO
        observacao_inicial = "Pedido de nova coleta registrado para triagem."

    historico_inicial: list[dict[str, Any]] = [
        {
            "status_anterior": None,
            "status_novo": status_inicial.value,
            "status_stapi": mapear_status_para_stapi(status_inicial),
            "em_utc": agora.isoformat(),
            "ator_id": str(usuario.id),
            "observacao": observacao_inicial,
            "visivel_solicitante": True,
        }
    ]
    if possui_cobertura_oculta:
        historico_inicial.append(
            {
                "status_anterior": status_inicial.value,
                "status_novo": status_inicial.value,
                "status_stapi": mapear_status_para_stapi(status_inicial),
                "em_utc": agora.isoformat(),
                "ator_id": str(usuario.id),
                "observacao": (
                    "Triagem interna COPE: detectada cobertura prévia em acervo restrito oculto "
                    f"({', '.join(cenas_ocultas_ids)})."
                ),
                "visivel_solicitante": False,
            }
        )

    pedido = PedidoImageamento(
        id=uuid4(),
        protocolo=protocolo,
        solicitante_id=usuario.id,
        engenheiro_responsavel_id=None,
        sistema_espacial_id=sistema_espacial_id,
        cena_stac_id=cena_stac_id,
        modalidade=payload.modalidade.value,
        status=status_inicial.value,
        status_stapi=mapear_status_para_stapi(status_inicial),
        prioridade=payload.prioridade.value,
        finalidade=payload.finalidade,
        orgao_demandante=orgao,
        geometria_aoi=geometria_db,
        bbox_aoi=bbox_aoi,
        janela_inicio=payload.janela_inicio,
        janela_fim=payload.janela_fim,
        justificativa=payload.justificativa,
        motivo_rejeicao=None,
        parametros_solicitados=dict(payload.parametros_solicitados or {}),
        possui_cobertura_acervo_oculta=possui_cobertura_oculta,
        ordem_externa_zona3_id=None,
        historico=historico_inicial,
        criado_em=agora,
        atualizado_em=agora,
    )
    db.add(pedido)
    await db.flush()

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="PEDIDO_CRIAR",
        recurso_tipo="PEDIDO_IMAGEAMENTO",
        recurso_id=str(pedido.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo=status_inicial.value,
        detalhes={
            "protocolo": pedido.protocolo,
            "modalidade": pedido.modalidade,
            "prioridade": pedido.prioridade,
        },
    )
    await db.commit()

    if usuario.perfil == PerfilUsuario.ENGENHEIRO_COPE.value:
        return PedidoImageamentoEngenheiroOut.de_modelo(pedido)
    return PedidoImageamentoSolicitanteOut.de_modelo(pedido)


async def listar_pedidos_usuario(
    db: AsyncSession,
    usuario: Usuario,
    *,
    status: StatusPedido | None = None,
    modalidade: ModalidadePedido | None = None,
    limit: int = 20,
    offset: int = 0,
) -> ListaPedidosSolicitantePaginadaOut | ListaPedidosEngenheiroPaginadaOut:
    """Lista pedidos aplicando isolamento estrito para o perfil SOLICITANTE."""
    validar_conta_ativa(usuario)
    stmt = select(PedidoImageamento)

    if usuario.perfil == PerfilUsuario.SOLICITANTE.value:
        stmt = stmt.where(PedidoImageamento.solicitante_id == usuario.id)
    if status is not None:
        stmt = stmt.where(PedidoImageamento.status == status.value)
    if modalidade is not None:
        stmt = stmt.where(PedidoImageamento.modalidade == modalidade.value)

    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    itens = (
        await db.execute(
            stmt.order_by(PedidoImageamento.criado_em.desc()).limit(limit).offset(offset)
        )
    ).scalars().all()

    if usuario.perfil == PerfilUsuario.ENGENHEIRO_COPE.value:
        return ListaPedidosEngenheiroPaginadaOut(
            total=total,
            limit=limit,
            offset=offset,
            itens=[PedidoImageamentoEngenheiroOut.de_modelo(p) for p in itens],
        )

    return ListaPedidosSolicitantePaginadaOut(
        total=total,
        limit=limit,
        offset=offset,
        itens=[PedidoImageamentoSolicitanteOut.de_modelo(p) for p in itens],
    )


async def obter_pedido_por_id(
    db: AsyncSession,
    usuario: Usuario,
    pedido_id: UUID,
    *,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> PedidoImageamentoSolicitanteOut | PedidoImageamentoEngenheiroOut:
    """Obtém pedido por ID com isolamento estrito (404 para outro SOLICITANTE)."""
    validar_conta_ativa(usuario)
    pedido = (
        await db.execute(select(PedidoImageamento).where(PedidoImageamento.id == pedido_id))
    ).scalar_one_or_none()

    if pedido is None or (
        usuario.perfil == PerfilUsuario.SOLICITANTE.value and pedido.solicitante_id != usuario.id
    ):
        await _registrar_negacao_pedido(
            db,
            correlation_id=correlation_id,
            usuario=usuario,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="PEDIDO_OBTER",
            recurso_tipo="PEDIDO_IMAGEAMENTO",
            recurso_id=str(pedido_id),
            motivo_codigo="RECURSO_NAO_ENCONTRADO",
        )
        raise RecursoNaoEncontradoError("Pedido não encontrado.")

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="PEDIDO_OBTER",
        recurso_tipo="PEDIDO_IMAGEAMENTO",
        recurso_id=str(pedido.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo=pedido.status,
    )
    await db.commit()

    if usuario.perfil == PerfilUsuario.ENGENHEIRO_COPE.value:
        return PedidoImageamentoEngenheiroOut.de_modelo(pedido)
    return PedidoImageamentoSolicitanteOut.de_modelo(pedido)
