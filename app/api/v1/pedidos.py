"""Endpoints do Centralizador de Pedidos STAPI e Antiduplicidade Espacial Segura."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import extrair_contexto_requisicao, get_current_active_user
from app.core.database import get_db
from app.models.pedido_imageamento import ModalidadePedido, StatusPedido
from app.models.usuario import Usuario
from app.schemas.pedido_imageamento import (
    CriarPedidoIn,
    ListaPedidosEngenheiroPaginadaOut,
    ListaPedidosSolicitantePaginadaOut,
    PedidoImageamentoEngenheiroOut,
    PedidoImageamentoSolicitanteOut,
    VerificarAcervoIn,
    VerificarAcervoOut,
)
from app.services.pedido_service import (
    criar_pedido_imageamento,
    listar_pedidos_usuario,
    obter_pedido_por_id,
    verificar_acervo_para_pedido,
)

router = APIRouter(prefix="/pedidos", tags=["Pedidos STAPI"])


@router.post(
    "/verificar-acervo",
    response_model=VerificarAcervoOut,
    summary="Pré-verificação espacial anti-duplicidade com proteção anti-oracle (0,5°) e modo SILENCIOSO",
)
async def verificar_acervo_pedido(
    payload: VerificarAcervoIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> VerificarAcervoOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await verificar_acervo_para_pedido(
        db,
        usuario,
        payload,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=PedidoImageamentoSolicitanteOut | PedidoImageamentoEngenheiroOut,
    summary="Cria pedido STAPI (NOVA_COLETA, ATENDIMENTO_ACERVO ou LIBERACAO_ACESSO)",
)
async def criar_pedido(
    payload: CriarPedidoIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> PedidoImageamentoSolicitanteOut | PedidoImageamentoEngenheiroOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await criar_pedido_imageamento(
        db,
        usuario,
        payload,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )


@router.get(
    "",
    response_model=ListaPedidosSolicitantePaginadaOut | ListaPedidosEngenheiroPaginadaOut,
    summary="Lista pedidos com isolamento estrito por solicitante e omissão de campos internos",
)
async def listar_pedidos(
    status_filtro: StatusPedido | None = Query(default=None, alias="status"),
    modalidade: ModalidadePedido | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> ListaPedidosSolicitantePaginadaOut | ListaPedidosEngenheiroPaginadaOut:
    return await listar_pedidos_usuario(
        db,
        usuario,
        status=status_filtro,
        modalidade=modalidade,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{pedido_id}",
    response_model=PedidoImageamentoSolicitanteOut | PedidoImageamentoEngenheiroOut,
    summary="Obtém detalhes de um pedido com isolamento estrito (404 se pertencer a outro solicitante)",
)
async def obter_pedido(
    pedido_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    usuario: Usuario = Depends(get_current_active_user),
) -> PedidoImageamentoSolicitanteOut | PedidoImageamentoEngenheiroOut:
    correlation_id, ip_origem, user_agent = extrair_contexto_requisicao(request)
    return await obter_pedido_por_id(
        db,
        usuario,
        pedido_id,
        correlation_id=correlation_id,
        ip_origem=ip_origem,
        user_agent=user_agent,
    )
