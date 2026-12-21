"""Serviço operacional da Fila do Engenheiro COPE, máquina STAPI e demandas concorrentes."""

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from geoalchemy2 import functions as geo_func
from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import Select

from app.core.exceptions import (
    RecursoNaoEncontradoError,
    RequisicaoInvalidaError,
    SegregacaoAdminError,
    TransicaoEstadoPedidoInvalidaError,
)
from app.models.auditoria import DecisaoAuditoria
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.pedido_imageamento import (
    ModalidadePedido,
    PedidoImageamento,
    PrioridadePedido,
    StatusPedido,
    mapear_status_para_stapi,
)
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import PerfilUsuario, Usuario
from app.schemas.fila_cope import (
    AprovarLiberacaoIn,
    AtenderAcervoIn,
    AvancarStatusIn,
    DemandaConcorrenteResumoOut,
    ItemFilaCopeOut,
    ListaFilaCopePaginadaOut,
    OrdenacaoFilaCope,
    RejeitarPedidoIn,
    RepriorizarPedidoIn,
)
from app.schemas.pedido_imageamento import PedidoImageamentoEngenheiroOut
from app.services.audit_service import registrar_evento_auditoria
from app.services.connectors.base import SpaceSystemConnector, StatusOrdemZona3
from app.services.permissions import validar_conta_ativa

STATUS_PEDIDO_ABERTOS = frozenset(
    {
        StatusPedido.SOLICITADO.value,
        StatusPedido.TRIAGEM.value,
        StatusPedido.AGUARDANDO_LIBERACAO.value,
        StatusPedido.APROVADO.value,
        StatusPedido.EM_COLETA.value,
    }
)

STATUS_PEDIDO_TERMINAIS = frozenset(
    {
        StatusPedido.ENTREGUE.value,
        StatusPedido.REJEITADO.value,
    }
)

TRANSICOES_AVANCO_VALIDAS: dict[StatusPedido, frozenset[StatusPedido]] = {
    StatusPedido.SOLICITADO: frozenset({StatusPedido.TRIAGEM, StatusPedido.AGUARDANDO_LIBERACAO}),
    StatusPedido.TRIAGEM: frozenset({StatusPedido.APROVADO, StatusPedido.AGUARDANDO_LIBERACAO}),
    StatusPedido.AGUARDANDO_LIBERACAO: frozenset({StatusPedido.TRIAGEM}),
    StatusPedido.APROVADO: frozenset({StatusPedido.EM_COLETA}),
    StatusPedido.EM_COLETA: frozenset(),
    StatusPedido.ENTREGUE: frozenset(),
    StatusPedido.REJEITADO: frozenset(),
}


def anexar_historico_append_only(
    pedido: PedidoImageamento,
    *,
    status_anterior: StatusPedido | str | None,
    status_novo: StatusPedido | str,
    ator_id: UUID,
    observacao: str,
    visivel_solicitante: bool = True,
) -> None:
    """Adiciona evento ao histórico JSONB por reatribuição imutável (append-only)."""
    anterior_val = (
        status_anterior.value if isinstance(status_anterior, StatusPedido) else status_anterior
    )
    novo_enum = StatusPedido(status_novo) if isinstance(status_novo, str) else status_novo
    agora = datetime.now(timezone.utc)
    evento = {
        "status_anterior": anterior_val,
        "status_novo": novo_enum.value,
        "status_stapi": mapear_status_para_stapi(novo_enum),
        "em_utc": agora.isoformat(),
        "ator_id": str(ator_id),
        "observacao": observacao,
        "visivel_solicitante": visivel_solicitante,
    }
    pedido.historico = [*(pedido.historico or []), evento]
    pedido.atualizado_em = agora


async def _registrar_negacao_fila(
    db: AsyncSession,
    *,
    correlation_id: str,
    usuario: Usuario,
    ip_origem: str,
    user_agent: str,
    acao: str,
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
        recurso_tipo="PEDIDO_IMAGEAMENTO",
        recurso_id=recurso_id,
        classificacao_recurso=classificacao_recurso,
        decisao=DecisaoAuditoria.NEGADO,
        motivo_codigo=motivo_codigo,
        detalhes=dict(detalhes or {}),
    )
    await db.commit()


async def carregar_pedido_ou_404(
    db: AsyncSession,
    pedido_id: UUID,
    *,
    usuario: Usuario,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
    acao: str,
) -> PedidoImageamento:
    pedido = (
        await db.execute(select(PedidoImageamento).where(PedidoImageamento.id == pedido_id))
    ).scalar_one_or_none()
    if pedido is None:
        await _registrar_negacao_fila(
            db,
            correlation_id=correlation_id,
            usuario=usuario,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao=acao,
            recurso_id=str(pedido_id),
            motivo_codigo="PEDIDO_NAO_ENCONTRADO",
        )
        raise RecursoNaoEncontradoError("Pedido não encontrado na fila do COPE.")
    return pedido


def _condicao_par_concorrente(p1: Any, p2: Any):
    return and_(
        p1.id != p2.id,
        p1.status.in_(STATUS_PEDIDO_ABERTOS),
        p2.status.in_(STATUS_PEDIDO_ABERTOS),
        p1.geometria_aoi.is_not(None),
        p2.geometria_aoi.is_not(None),
        p1.sistema_espacial_id.is_not(None),
        p1.sistema_espacial_id == p2.sistema_espacial_id,
        geo_func.ST_Intersects(p1.geometria_aoi, p2.geometria_aoi),
        or_(p1.janela_inicio.is_(None), p2.janela_fim.is_(None), p1.janela_inicio <= p2.janela_fim),
        or_(p1.janela_fim.is_(None), p2.janela_inicio.is_(None), p2.janela_inicio <= p1.janela_fim),
    )


def construir_query_demandas_concorrentes(pedido_ids: list[UUID]):
    """Constrói query PostGIS identificando pares de pedidos abertos concorrentes."""
    p1 = aliased(PedidoImageamento, name="pedido_base")
    p2 = aliased(PedidoImageamento, name="pedido_concorrente")
    return (
        select(p1.id, p2)
        .where(
            p1.id.in_(pedido_ids),
            _condicao_par_concorrente(p1, p2),
        )
        .order_by(p2.criado_em.asc())
    )


def construir_query_fila_cope(
    *,
    status: StatusPedido | None = None,
    apenas_abertos: bool = False,
    modalidade: ModalidadePedido | None = None,
    prioridade: PrioridadePedido | None = None,
    sistema_codigo: str | None = None,
    possui_cobertura_acervo_oculta: bool | None = None,
    apenas_concorrentes: bool = False,
    orgao_demandante: str | None = None,
    ordenacao: OrdenacaoFilaCope = OrdenacaoFilaCope.PRIORIDADE_E_DATA,
) -> Select[tuple[PedidoImageamento]]:
    """Constrói query SQL da Fila do Engenheiro COPE com filtros e ordenação."""
    stmt = select(PedidoImageamento)
    clausulas = []

    if status is not None:
        clausulas.append(PedidoImageamento.status == status.value)
    elif apenas_abertos:
        clausulas.append(PedidoImageamento.status.in_(STATUS_PEDIDO_ABERTOS))

    if modalidade is not None:
        clausulas.append(PedidoImageamento.modalidade == modalidade.value)

    if prioridade is not None:
        clausulas.append(PedidoImageamento.prioridade == prioridade.value)

    if possui_cobertura_acervo_oculta is not None:
        clausulas.append(
            PedidoImageamento.possui_cobertura_acervo_oculta.is_(possui_cobertura_acervo_oculta)
        )

    if orgao_demandante and orgao_demandante.strip():
        clausulas.append(
            PedidoImageamento.orgao_demandante.ilike(f"%{orgao_demandante.strip()}%")
        )

    if sistema_codigo and sistema_codigo.strip():
        stmt = stmt.join(
            SistemaEspacial,
            PedidoImageamento.sistema_espacial_id == SistemaEspacial.id,
        )
        clausulas.append(func.upper(SistemaEspacial.codigo) == sistema_codigo.strip().upper())

    if apenas_concorrentes:
        p2 = aliased(PedidoImageamento, name="concorrente_exists")
        clausulas.append(exists(select(p2.id).where(_condicao_par_concorrente(PedidoImageamento, p2))))

    if clausulas:
        stmt = stmt.where(*clausulas)

    if ordenacao == OrdenacaoFilaCope.CRIADO_EM_DESC:
        stmt = stmt.order_by(PedidoImageamento.criado_em.desc())
    elif ordenacao == OrdenacaoFilaCope.ATUALIZADO_EM_DESC:
        stmt = stmt.order_by(PedidoImageamento.atualizado_em.desc())
    else:
        peso_prioridade = case(
            (PedidoImageamento.prioridade == PrioridadePedido.CRITICA.value, 1),
            (PedidoImageamento.prioridade == PrioridadePedido.ALTA.value, 2),
            (PedidoImageamento.prioridade == PrioridadePedido.MEDIA.value, 3),
            else_=4,
        )
        stmt = stmt.order_by(peso_prioridade.asc(), PedidoImageamento.criado_em.asc())

    return stmt


async def detectar_demandas_concorrentes(
    db: AsyncSession,
    pedido_ids: list[UUID],
) -> dict[UUID, list[DemandaConcorrenteResumoOut]]:
    """Mapeia para cada pedido os demais pedidos abertos concorrentes no PostGIS."""
    if not pedido_ids:
        return {}
    stmt = construir_query_demandas_concorrentes(pedido_ids)
    linhas = (await db.execute(stmt)).all()
    mapa: dict[UUID, list[DemandaConcorrenteResumoOut]] = defaultdict(list)
    for pedido_id, conc in linhas:
        mapa[pedido_id].append(
            DemandaConcorrenteResumoOut(
                id=conc.id,
                protocolo=conc.protocolo,
                status=StatusPedido(conc.status),
                prioridade=PrioridadePedido(conc.prioridade),
                orgao_demandante=conc.orgao_demandante,
                sistema_espacial_id=conc.sistema_espacial_id,
                janela_inicio=conc.janela_inicio,
                janela_fim=conc.janela_fim,
            )
        )
    return mapa


async def listar_fila_cope(
    db: AsyncSession,
    *,
    status: StatusPedido | None = None,
    apenas_abertos: bool = False,
    modalidade: ModalidadePedido | None = None,
    prioridade: PrioridadePedido | None = None,
    sistema_codigo: str | None = None,
    possui_cobertura_acervo_oculta: bool | None = None,
    apenas_concorrentes: bool = False,
    orgao_demandante: str | None = None,
    ordenacao: OrdenacaoFilaCope = OrdenacaoFilaCope.PRIORIDADE_E_DATA,
    limit: int = 20,
    offset: int = 0,
) -> ListaFilaCopePaginadaOut:
    """Lista pedidos da fila COPE com filtros, ordenação e detecção de concorrência."""
    stmt = construir_query_fila_cope(
        status=status,
        apenas_abertos=apenas_abertos,
        modalidade=modalidade,
        prioridade=prioridade,
        sistema_codigo=sistema_codigo,
        possui_cobertura_acervo_oculta=possui_cobertura_acervo_oculta,
        apenas_concorrentes=apenas_concorrentes,
        orgao_demandante=orgao_demandante,
        ordenacao=ordenacao,
    )
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    pedidos = (await db.execute(stmt.limit(limit).offset(offset))).scalars().all()
    mapa_concorrentes = await detectar_demandas_concorrentes(db, [p.id for p in pedidos])

    itens = [
        ItemFilaCopeOut.de_modelo_com_concorrencia(p, mapa_concorrentes.get(p.id, []))
        for p in pedidos
    ]
    return ListaFilaCopePaginadaOut(
        total=total,
        limit=limit,
        offset=offset,
        itens=itens,
    )


async def obter_item_fila_cope(
    db: AsyncSession,
    pedido_id: UUID,
    *,
    usuario: Usuario,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> ItemFilaCopeOut:
    """Obtém detalhes de um pedido na fila COPE com demandas concorrentes associadas."""
    pedido = await carregar_pedido_ou_404(
        db,
        pedido_id,
        usuario=usuario,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_DETALHE",
    )
    mapa_concorrentes = await detectar_demandas_concorrentes(db, [pedido.id])
    return ItemFilaCopeOut.de_modelo_com_concorrencia(
        pedido,
        mapa_concorrentes.get(pedido.id, []),
    )


async def _conceder_autorizacao_nominal_cena_restrita(
    db: AsyncSession,
    *,
    solicitante_id: UUID,
    cena_id: UUID,
) -> None:
    """Inclui cena_id de forma atômica e idempotente em usuario.cenas_restritas_autorizadas_ids."""
    solicitante = (
        await db.execute(
            select(Usuario).where(Usuario.id == solicitante_id).with_for_update()
        )
    ).scalar_one_or_none()
    if solicitante is None:
        raise RecursoNaoEncontradoError("Usuário solicitante não encontrado para liberação.")

    validar_conta_ativa(solicitante)
    if solicitante.perfil == PerfilUsuario.ADMIN.value:
        raise SegregacaoAdminError(
            "Segregação de funções: conta ADMIN não pode receber liberação nominal para cena RESTRITA."
        )

    if solicitante.perfil != PerfilUsuario.SOLICITANTE.value:
        return

    atuais = [UUID(str(item)) for item in (solicitante.cenas_restritas_autorizadas_ids or ())]
    if cena_id not in atuais:
        solicitante.cenas_restritas_autorizadas_ids = [*atuais, cena_id]
        solicitante.atualizado_em = datetime.now(timezone.utc)


async def repriorizar_pedido(
    db: AsyncSession,
    *,
    pedido_id: UUID,
    engenheiro: Usuario,
    payload: RepriorizarPedidoIn,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> PedidoImageamentoEngenheiroOut:
    """Altera prioridade de pedido aberto exigindo justificativa e trilha auditável."""
    pedido = await carregar_pedido_ou_404(
        db,
        pedido_id,
        usuario=engenheiro,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_REPRIORIZAR",
    )
    if pedido.status in STATUS_PEDIDO_TERMINAIS:
        await _registrar_negacao_fila(
            db,
            correlation_id=correlation_id,
            usuario=engenheiro,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="FILA_COPE_REPRIORIZAR",
            recurso_id=str(pedido.id),
            motivo_codigo="PEDIDO_TERMINAL",
            detalhes={"status_atual": pedido.status},
        )
        raise TransicaoEstadoPedidoInvalidaError(
            f"Não é possível repriorizar pedido já finalizado ({pedido.status})."
        )

    prioridade_anterior = pedido.prioridade
    pedido.prioridade = payload.prioridade.value
    if pedido.engenheiro_responsavel_id is None:
        pedido.engenheiro_responsavel_id = engenheiro.id

    anexar_historico_append_only(
        pedido,
        status_anterior=pedido.status,
        status_novo=pedido.status,
        ator_id=engenheiro.id,
        observacao=(
            f"Prioridade alterada de {prioridade_anterior} para {payload.prioridade.value}. "
            f"Justificativa: {payload.justificativa}"
        ),
        visivel_solicitante=payload.visivel_solicitante,
    )

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=engenheiro.id,
        perfil_snapshot=engenheiro.perfil,
        status_conta_snapshot=engenheiro.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_REPRIORIZAR",
        recurso_tipo="PEDIDO_IMAGEAMENTO",
        recurso_id=str(pedido.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo=payload.prioridade.value,
        detalhes={
            "prioridade_anterior": prioridade_anterior,
            "prioridade_nova": payload.prioridade.value,
            "justificativa": payload.justificativa,
        },
    )
    await db.commit()
    return PedidoImageamentoEngenheiroOut.de_modelo(pedido)


async def atender_pedido_pelo_acervo(
    db: AsyncSession,
    *,
    pedido_id: UUID,
    engenheiro: Usuario,
    payload: AtenderAcervoIn,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> PedidoImageamentoEngenheiroOut:
    """Vincula cena existente ao pedido e conclui como ENTREGUE (autorizando se RESTRITA)."""
    pedido = await carregar_pedido_ou_404(
        db,
        pedido_id,
        usuario=engenheiro,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_ATENDER_ACERVO",
    )
    if pedido.status in STATUS_PEDIDO_TERMINAIS or pedido.status == StatusPedido.EM_COLETA.value:
        await _registrar_negacao_fila(
            db,
            correlation_id=correlation_id,
            usuario=engenheiro,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="FILA_COPE_ATENDER_ACERVO",
            recurso_id=str(pedido.id),
            motivo_codigo="TRANSICAO_ESTADO_INVALIDA",
            detalhes={"status_atual": pedido.status},
        )
        raise TransicaoEstadoPedidoInvalidaError(
            f"Atendimento pelo acervo não permitido no status atual ({pedido.status})."
        )

    cena = (
        await db.execute(select(CenaStac).where(CenaStac.id == payload.cena_stac_id))
    ).scalar_one_or_none()
    if cena is None:
        await _registrar_negacao_fila(
            db,
            correlation_id=correlation_id,
            usuario=engenheiro,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="FILA_COPE_ATENDER_ACERVO",
            recurso_id=str(pedido.id),
            motivo_codigo="CENA_NAO_ENCONTRADA",
            detalhes={"cena_stac_id": str(payload.cena_stac_id)},
        )
        raise RecursoNaoEncontradoError("Cena STAC informada para atendimento não encontrada.")

    if cena.classificacao == ClassificacaoCena.RESTRITA.value:
        await _conceder_autorizacao_nominal_cena_restrita(
            db,
            solicitante_id=pedido.solicitante_id,
            cena_id=cena.id,
        )

    status_anterior = pedido.status
    pedido.cena_stac_id = cena.id
    if pedido.sistema_espacial_id is None:
        pedido.sistema_espacial_id = cena.sistema_espacial_id
    pedido.engenheiro_responsavel_id = engenheiro.id
    pedido.status = StatusPedido.ENTREGUE.value
    pedido.status_stapi = mapear_status_para_stapi(StatusPedido.ENTREGUE)

    anexar_historico_append_only(
        pedido,
        status_anterior=status_anterior,
        status_novo=StatusPedido.ENTREGUE,
        ator_id=engenheiro.id,
        observacao=payload.observacao,
        visivel_solicitante=True,
    )

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=engenheiro.id,
        perfil_snapshot=engenheiro.perfil,
        status_conta_snapshot=engenheiro.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_ATENDER_ACERVO",
        recurso_tipo="PEDIDO_IMAGEAMENTO",
        recurso_id=str(pedido.id),
        classificacao_recurso=cena.classificacao,
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="ENTREGUE_ACERVO",
        detalhes={"cena_stac_id": str(cena.id), "stac_id": cena.stac_id},
    )
    await db.commit()
    return PedidoImageamentoEngenheiroOut.de_modelo(pedido)


async def aprovar_liberacao_acesso(
    db: AsyncSession,
    *,
    pedido_id: UUID,
    engenheiro: Usuario,
    payload: AprovarLiberacaoIn,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> PedidoImageamentoEngenheiroOut:
    """Aprova LIBERACAO_ACESSO, autoriza cena_id atomicamente e conclui como ENTREGUE."""
    pedido = await carregar_pedido_ou_404(
        db,
        pedido_id,
        usuario=engenheiro,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_APROVAR_LIBERACAO",
    )

    if pedido.modalidade != ModalidadePedido.LIBERACAO_ACESSO.value:
        await _registrar_negacao_fila(
            db,
            correlation_id=correlation_id,
            usuario=engenheiro,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="FILA_COPE_APROVAR_LIBERACAO",
            recurso_id=str(pedido.id),
            motivo_codigo="MODALIDADE_INCOMPATIVEL",
            detalhes={"modalidade": pedido.modalidade},
        )
        raise TransicaoEstadoPedidoInvalidaError(
            "Aprovação de liberação aplica-se apenas a pedidos da modalidade LIBERACAO_ACESSO."
        )

    if pedido.status not in {
        StatusPedido.AGUARDANDO_LIBERACAO.value,
        StatusPedido.TRIAGEM.value,
        StatusPedido.SOLICITADO.value,
    }:
        await _registrar_negacao_fila(
            db,
            correlation_id=correlation_id,
            usuario=engenheiro,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="FILA_COPE_APROVAR_LIBERACAO",
            recurso_id=str(pedido.id),
            motivo_codigo="TRANSICAO_ESTADO_INVALIDA",
            detalhes={"status_atual": pedido.status},
        )
        raise TransicaoEstadoPedidoInvalidaError(
            f"Pedido em status '{pedido.status}' não pode receber aprovação de liberação."
        )

    if pedido.cena_stac_id is None:
        raise RequisicaoInvalidaError("Pedido de liberação de acesso sem 'cena_stac_id' vinculado.")

    cena = (
        await db.execute(select(CenaStac).where(CenaStac.id == pedido.cena_stac_id))
    ).scalar_one_or_none()
    if cena is None:
        raise RecursoNaoEncontradoError("Cena vinculada ao pedido não encontrada.")
    if cena.classificacao != ClassificacaoCena.RESTRITA.value:
        raise RequisicaoInvalidaError("Apenas cenas RESTRITA passam por liberação nominal.")

    await _conceder_autorizacao_nominal_cena_restrita(
        db,
        solicitante_id=pedido.solicitante_id,
        cena_id=cena.id,
    )

    status_anterior = pedido.status
    pedido.engenheiro_responsavel_id = engenheiro.id
    pedido.status = StatusPedido.ENTREGUE.value
    pedido.status_stapi = mapear_status_para_stapi(StatusPedido.ENTREGUE)

    anexar_historico_append_only(
        pedido,
        status_anterior=status_anterior,
        status_novo=StatusPedido.ENTREGUE,
        ator_id=engenheiro.id,
        observacao=payload.observacao,
        visivel_solicitante=True,
    )

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=engenheiro.id,
        perfil_snapshot=engenheiro.perfil,
        status_conta_snapshot=engenheiro.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_APROVAR_LIBERACAO",
        recurso_tipo="PEDIDO_IMAGEAMENTO",
        recurso_id=str(pedido.id),
        classificacao_recurso=cena.classificacao,
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="LIBERACAO_NOMINAL_CONCEDIDA",
        detalhes={
            "solicitante_id": str(pedido.solicitante_id),
            "cena_stac_id": str(cena.id),
        },
    )
    await db.commit()
    return PedidoImageamentoEngenheiroOut.de_modelo(pedido)


async def rejeitar_pedido(
    db: AsyncSession,
    *,
    pedido_id: UUID,
    engenheiro: Usuario,
    payload: RejeitarPedidoIn,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> PedidoImageamentoEngenheiroOut:
    """Rejeita pedido aberto registrando motivo obrigatório e trilha auditável."""
    pedido = await carregar_pedido_ou_404(
        db,
        pedido_id,
        usuario=engenheiro,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_REJEITAR",
    )
    if pedido.status in STATUS_PEDIDO_TERMINAIS:
        await _registrar_negacao_fila(
            db,
            correlation_id=correlation_id,
            usuario=engenheiro,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="FILA_COPE_REJEITAR",
            recurso_id=str(pedido.id),
            motivo_codigo="TRANSICAO_ESTADO_INVALIDA",
            detalhes={"status_atual": pedido.status},
        )
        raise TransicaoEstadoPedidoInvalidaError(
            f"Não é possível rejeitar pedido já finalizado ({pedido.status})."
        )

    status_anterior = pedido.status
    pedido.engenheiro_responsavel_id = engenheiro.id
    pedido.status = StatusPedido.REJEITADO.value
    pedido.status_stapi = mapear_status_para_stapi(StatusPedido.REJEITADO)
    pedido.motivo_rejeicao = payload.motivo

    anexar_historico_append_only(
        pedido,
        status_anterior=status_anterior,
        status_novo=StatusPedido.REJEITADO,
        ator_id=engenheiro.id,
        observacao=f"Pedido rejeitado. Motivo: {payload.motivo}",
        visivel_solicitante=True,
    )

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=engenheiro.id,
        perfil_snapshot=engenheiro.perfil,
        status_conta_snapshot=engenheiro.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_REJEITAR",
        recurso_tipo="PEDIDO_IMAGEAMENTO",
        recurso_id=str(pedido.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="REJEITADO",
        detalhes={"motivo": payload.motivo},
    )
    await db.commit()
    return PedidoImageamentoEngenheiroOut.de_modelo(pedido)


async def avancar_status_stapi(
    db: AsyncSession,
    *,
    pedido_id: UUID,
    engenheiro: Usuario,
    payload: AvancarStatusIn,
    conector: SpaceSystemConnector,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> PedidoImageamentoEngenheiroOut:
    """Avança a máquina de estados STAPI e submete ordem na Zona 3 ao entrar em EM_COLETA."""
    pedido = await carregar_pedido_ou_404(
        db,
        pedido_id,
        usuario=engenheiro,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_AVANCAR_STATUS",
    )

    status_atual = StatusPedido(pedido.status)
    permitidos = TRANSICOES_AVANCO_VALIDAS[status_atual]
    if payload.novo_status not in permitidos:
        await _registrar_negacao_fila(
            db,
            correlation_id=correlation_id,
            usuario=engenheiro,
            ip_origem=ip_origem,
            user_agent=user_agent,
            acao="FILA_COPE_AVANCAR_STATUS",
            recurso_id=str(pedido.id),
            motivo_codigo="TRANSICAO_ESTADO_INVALIDA",
            detalhes={
                "status_atual": status_atual.value,
                "status_solicitado": payload.novo_status.value,
            },
        )
        raise TransicaoEstadoPedidoInvalidaError(
            f"Transição inválida na máquina de estados STAPI: "
            f"'{status_atual.value}' -> '{payload.novo_status.value}'."
        )

    recibo_zona3 = None
    if payload.novo_status == StatusPedido.EM_COLETA:
        if pedido.modalidade != ModalidadePedido.NOVA_COLETA.value:
            await _registrar_negacao_fila(
                db,
                correlation_id=correlation_id,
                usuario=engenheiro,
                ip_origem=ip_origem,
                user_agent=user_agent,
                acao="FILA_COPE_AVANCAR_STATUS",
                recurso_id=str(pedido.id),
                motivo_codigo="MODALIDADE_NAO_SUPORTA_EM_COLETA",
                detalhes={"modalidade": pedido.modalidade},
            )
            raise TransicaoEstadoPedidoInvalidaError(
                "Apenas pedidos de NOVA_COLETA podem entrar em EM_COLETA."
            )
        if pedido.sistema_espacial_id is None:
            raise RequisicaoInvalidaError("Pedido sem sistema_espacial_id vinculado.")

        sistema = (
            await db.execute(
                select(SistemaEspacial).where(SistemaEspacial.id == pedido.sistema_espacial_id)
            )
        ).scalar_one_or_none()
        if sistema is None or not sistema.ativo or not sistema.suporta_nova_coleta:
            raise RequisicaoInvalidaError(
                "Sistema espacial vinculado está inativo ou indisponível para coleta."
            )

        recibo_zona3 = await conector.submeter_pedido_zona3(
            protocolo=pedido.protocolo,
            sistema_codigo=sistema.codigo,
            modalidade=pedido.modalidade,
            payload={
                "pedido_id": str(pedido.id),
                "prioridade": pedido.prioridade,
                "bbox_aoi": pedido.bbox_aoi,
                "janela_inicio": pedido.janela_inicio.isoformat() if pedido.janela_inicio else None,
                "janela_fim": pedido.janela_fim.isoformat() if pedido.janela_fim else None,
                "parametros_solicitados": pedido.parametros_solicitados,
            },
        )
        pedido.ordem_externa_zona3_id = recibo_zona3.ordem_externa_id

    pedido.engenheiro_responsavel_id = engenheiro.id
    pedido.status = payload.novo_status.value
    pedido.status_stapi = mapear_status_para_stapi(payload.novo_status)

    observacao_publica = payload.observacao or (
        "Coleta comandada ao segmento espacial."
        if payload.novo_status == StatusPedido.EM_COLETA
        else f"Status atualizado para {payload.novo_status.value}."
    )
    anexar_historico_append_only(
        pedido,
        status_anterior=status_atual,
        status_novo=payload.novo_status,
        ator_id=engenheiro.id,
        observacao=observacao_publica,
        visivel_solicitante=payload.visivel_solicitante,
    )
    if recibo_zona3 is not None:
        anexar_historico_append_only(
            pedido,
            status_anterior=payload.novo_status,
            status_novo=payload.novo_status,
            ator_id=engenheiro.id,
            observacao=(
                f"Ordem submetida à Zona 3 via SpaceSystemConnector: {recibo_zona3.ordem_externa_id}."
            ),
            visivel_solicitante=False,
        )

    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=engenheiro.id,
        perfil_snapshot=engenheiro.perfil,
        status_conta_snapshot=engenheiro.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_AVANCAR_STATUS",
        recurso_tipo="PEDIDO_IMAGEAMENTO",
        recurso_id=str(pedido.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo=f"{status_atual.value}->{payload.novo_status.value}",
        detalhes={
            "status_anterior": status_atual.value,
            "status_novo": payload.novo_status.value,
            "status_stapi": pedido.status_stapi,
            "ordem_externa_zona3_id": pedido.ordem_externa_zona3_id,
        },
    )
    await db.commit()
    return PedidoImageamentoEngenheiroOut.de_modelo(pedido)


async def consultar_andamento_zona3(
    db: AsyncSession,
    *,
    pedido_id: UUID,
    engenheiro: Usuario,
    conector: SpaceSystemConnector,
    correlation_id: str,
    ip_origem: str,
    user_agent: str,
) -> StatusOrdemZona3:
    """Consulta o andamento da ordem na Zona 3 via SpaceSystemConnector."""
    pedido = await carregar_pedido_ou_404(
        db,
        pedido_id,
        usuario=engenheiro,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_CONSULTAR_ZONA3",
    )
    if not pedido.ordem_externa_zona3_id:
        raise RequisicaoInvalidaError(
            "Este pedido ainda não possui ordem externa submetida na Zona 3."
        )

    andamento = await conector.consultar_ordem_zona3(pedido.ordem_externa_zona3_id)
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=engenheiro.id,
        perfil_snapshot=engenheiro.perfil,
        status_conta_snapshot=engenheiro.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_CONSULTAR_ZONA3",
        recurso_tipo="PEDIDO_IMAGEAMENTO",
        recurso_id=str(pedido.id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo=andamento.status_stapi,
        detalhes={
            "ordem_externa_zona3_id": pedido.ordem_externa_zona3_id,
            "progresso_pct": andamento.progresso_pct,
        },
    )
    await db.commit()
    return andamento
