"""Exportação central dos modelos ORM para registro no metadata do Alembic."""

from app.models.auditoria import (
    AlertaSeguranca,
    DecisaoAuditoria,
    LogAuditoria,
    SeveridadeAlerta,
    StatusAlerta,
)
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.job_entrega import (
    JobEntrega,
    ModoEntrega,
    PerfilEntrega,
    StatusJobEntrega,
)
from app.models.pedido_imageamento import (
    MAPA_STAPI_PARA_STATUS,
    MAPA_STATUS_PARA_STAPI,
    ModalidadePedido,
    PedidoImageamento,
    PrioridadePedido,
    StatusPedido,
    mapear_stapi_para_status_interno,
    mapear_status_para_stapi,
)
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import (
    EscopoDescobertaRestrita,
    PerfilUsuario,
    StatusConta,
    Usuario,
)

__all__ = [
    "AlertaSeguranca",
    "CenaStac",
    "ClassificacaoCena",
    "DecisaoAuditoria",
    "EscopoDescobertaRestrita",
    "JobEntrega",
    "LogAuditoria",
    "MAPA_STAPI_PARA_STATUS",
    "MAPA_STATUS_PARA_STAPI",
    "ModalidadePedido",
    "ModoEntrega",
    "PedidoImageamento",
    "PerfilEntrega",
    "PerfilUsuario",
    "PrioridadePedido",
    "SeveridadeAlerta",
    "SistemaEspacial",
    "StatusAlerta",
    "StatusConta",
    "StatusJobEntrega",
    "StatusPedido",
    "Usuario",
    "mapear_stapi_para_status_interno",
    "mapear_status_para_stapi",
]
