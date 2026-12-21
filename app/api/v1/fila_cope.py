"""Endpoints da Fila do Engenheiro COPE, máquina STAPI e Ingestão Catalogada."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    extrair_contexto_requisicao,
    require_engenheiro_cope,
    require_fila_cope_leitura,
)
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.models.auditoria import DecisaoAuditoria
from app.models.pedido_imageamento import ModalidadePedido, PrioridadePedido, StatusPedido
from app.models.usuario import Usuario
from app.schemas.fila_cope import (
    AprovarLiberacaoIn,
    AtenderAcervoIn,
    AvancarStatusIn,
    ConcluirIngestaoIn,
    ConcluirIngestaoOut,
    ItemFilaCopeOut,
    ListaFilaCopePaginadaOut,
    OrdenacaoFilaCope,
    RejeitarPedidoIn,
    RepriorizarPedidoIn,
)
from app.schemas.pedido_imageamento import PedidoImageamentoEngenheiroOut
from app.services.audit_service import registrar_evento_auditoria
from app.services.connectors import get_space_connector
from app.services.connectors.base import StatusOrdemZona3
from app.services.fila_cope_service import (
    aprovar_liberacao_acesso,
    atender_pedido_pelo_acervo,
    avancar_status_stapi,
    consultar_andamento_zona3,
    listar_fila_cope,
    obter_item_fila_cope,
    rejeitar_pedido,
    repriorizar_pedido,
)
from app.services.ingestao_service import concluir_ingestao_pedido
from app.services.storage_service import get_storage_service

router = APIRouter(prefix="/fila-cope", tags=["Fila do Engenheiro COPE"])


@router.get(
    "",
    response_model=ListaFilaCopePaginadaOut,
    summary="Lista pedidos da Fila do Engenheiro COPE com filtros e demandas concorrentes",
)
async def listar_fila(
    request: Request,
    status_filtro: StatusPedido | None = Query(default=None, alias="status"),
    apenas_abertos: bool = Query(default=False),
    modalidade: ModalidadePedido | None = Query(default=None),
    prioridade: PrioridadePedido | None = Query(default=None),
    sistema_codigo: str | None = Query(default=None),
    possui_cobertura_acervo_oculta: bool | None = Query(default=None),
    apenas_concorrentes: bool = Query(default=False),
    orgao_demandante: str | None = Query(default=None),
    ordenacao: OrdenacaoFilaCope = Query(default=OrdenacaoFilaCope.PRIORIDADE_E_DATA),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(require_fila_cope_leitura),
) -> ListaFilaCopePaginadaOut:
    resultado = await listar_fila_cope(
        db,
        status=status_filtro,
        apenas_abertos=apenas_abertos,
        modalidade=modalidade,
        prioridade=prioridade,
        sistema_codigo=sistema_codigo,
        possui_cobertura_acervo_oculta=possui_cobertura_acervo_oculta,
        apenas_concorrentes=apenas_concorrentes,
        orgao_demandante=orgao_demandante,
        ordenacao=ordenacao,
        limit=limit,
        offset=offset,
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
        acao="FILA_COPE_LISTAR",
        recurso_tipo="FILA_COPE",
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo="CONSULTA_FILA",
        detalhes={"total": resultado.total, "retornados": len(resultado.itens)},
    )
    await db.commit()
    return resultado


@router.get(
    "/{pedido_id}",
    response_model=ItemFilaCopeOut,
    summary="Obtém detalhes operacionais de um pedido na fila e seus concorrentes",
)
async def obter_detalhe_fila(
    pedido_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(require_fila_cope_leitura),
) -> ItemFilaCopeOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    item = await obter_item_fila_cope(
        db,
        pedido_id,
        usuario=usuario,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )
    await registrar_evento_auditoria(
        db,
        correlation_id=correlation_id,
        usuario_id=usuario.id,
        perfil_snapshot=usuario.perfil,
        status_conta_snapshot=usuario.status_conta,
        ip_origem=ip_origem,
        user_agent=user_agent,
        acao="FILA_COPE_DETALHE",
        recurso_tipo="PEDIDO_IMAGEAMENTO",
        recurso_id=str(pedido_id),
        decisao=DecisaoAuditoria.PERMITIDO,
        motivo_codigo=item.status.value,
    )
    await db.commit()
    return item


@router.post(
    "/{pedido_id}/repriorizar",
    response_model=PedidoImageamentoEngenheiroOut,
    summary="Reprioriza pedido na fila (exige justificativa obrigatória e trilha append-only)",
)
async def repriorizar(
    pedido_id: UUID,
    payload: RepriorizarPedidoIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    engenheiro: Usuario = Depends(require_engenheiro_cope),
) -> PedidoImageamentoEngenheiroOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await repriorizar_pedido(
        db,
        pedido_id=pedido_id,
        engenheiro=engenheiro,
        payload=payload,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.post(
    "/{pedido_id}/atender-acervo",
    response_model=PedidoImageamentoEngenheiroOut,
    summary="Atende pedido vinculando cena existente no acervo e conclui como ENTREGUE",
)
async def atender_acervo(
    pedido_id: UUID,
    payload: AtenderAcervoIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    engenheiro: Usuario = Depends(require_engenheiro_cope),
) -> PedidoImageamentoEngenheiroOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await atender_pedido_pelo_acervo(
        db,
        pedido_id=pedido_id,
        engenheiro=engenheiro,
        payload=payload,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.post(
    "/{pedido_id}/aprovar-liberacao",
    response_model=PedidoImageamentoEngenheiroOut,
    summary="Aprova LIBERACAO_ACESSO, autoriza cena_id atomicamente e conclui como ENTREGUE",
)
async def aprovar_liberacao(
    pedido_id: UUID,
    payload: AprovarLiberacaoIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    engenheiro: Usuario = Depends(require_engenheiro_cope),
) -> PedidoImageamentoEngenheiroOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await aprovar_liberacao_acesso(
        db,
        pedido_id=pedido_id,
        engenheiro=engenheiro,
        payload=payload,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.post(
    "/{pedido_id}/rejeitar",
    response_model=PedidoImageamentoEngenheiroOut,
    summary="Rejeita pedido com motivo obrigatório e trilha imutável",
)
async def rejeitar(
    pedido_id: UUID,
    payload: RejeitarPedidoIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    engenheiro: Usuario = Depends(require_engenheiro_cope),
) -> PedidoImageamentoEngenheiroOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await rejeitar_pedido(
        db,
        pedido_id=pedido_id,
        engenheiro=engenheiro,
        payload=payload,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.post(
    "/{pedido_id}/avancar-status",
    response_model=PedidoImageamentoEngenheiroOut,
    summary="Avança máquina de estados STAPI e submete ordem à Zona 3 ao entrar em EM_COLETA",
)
async def avancar_status(
    pedido_id: UUID,
    payload: AvancarStatusIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    engenheiro: Usuario = Depends(require_engenheiro_cope),
) -> PedidoImageamentoEngenheiroOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    conector = get_space_connector(settings)
    return await avancar_status_stapi(
        db,
        pedido_id=pedido_id,
        engenheiro=engenheiro,
        payload=payload,
        conector=conector,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.get(
    "/{pedido_id}/ordem-zona3",
    response_model=StatusOrdemZona3,
    summary="Consulta andamento da ordem submetida à Zona 3 via SpaceSystemConnector",
)
async def consultar_ordem_zona3(
    pedido_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    engenheiro: Usuario = Depends(require_engenheiro_cope),
) -> StatusOrdemZona3:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    conector = get_space_connector(settings)
    return await consultar_andamento_zona3(
        db,
        pedido_id=pedido_id,
        engenheiro=engenheiro,
        conector=conector,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.post(
    "/{pedido_id}/concluir-ingestao",
    response_model=ConcluirIngestaoOut,
    summary="Conclui ingestão (EM_COLETA -> ENTREGUE), publica COG leve segregado e cataloga CenaStac",
)
async def concluir_ingestao(
    pedido_id: UUID,
    payload: ConcluirIngestaoIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    engenheiro: Usuario = Depends(require_engenheiro_cope),
) -> ConcluirIngestaoOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    conector = get_space_connector(settings)
    storage = get_storage_service(settings)
    return await concluir_ingestao_pedido(
        db,
        pedido_id=pedido_id,
        engenheiro=engenheiro,
        payload=payload,
        conector=conector,
        storage=storage,
        settings=settings,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )
