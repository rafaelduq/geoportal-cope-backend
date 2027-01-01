"""Agregador de rotas da API v1."""

from fastapi import APIRouter

from app.api.v1 import (
    admin,
    aoi,
    auth,
    cenas,
    entregas,
    fila_cope,
    indicadores,
    pedidos,
    sistemas,
    stac,
    tiles,
)

api_v1_router = APIRouter()
api_v1_router.include_router(auth.router)
api_v1_router.include_router(sistemas.router)
api_v1_router.include_router(cenas.router)
api_v1_router.include_router(aoi.router)
api_v1_router.include_router(stac.router)
api_v1_router.include_router(tiles.router)
api_v1_router.include_router(pedidos.router)
api_v1_router.include_router(fila_cope.router)
api_v1_router.include_router(entregas.router)
api_v1_router.include_router(indicadores.router)
api_v1_router.include_router(admin.router)
