"""Agregador de rotas da API v1."""

from fastapi import APIRouter

from app.api.v1 import auth, cenas, sistemas

api_v1_router = APIRouter()
api_v1_router.include_router(auth.router)
api_v1_router.include_router(sistemas.router)
api_v1_router.include_router(cenas.router)
