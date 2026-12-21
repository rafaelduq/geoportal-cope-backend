"""Ponto de entrada FastAPI do Geoportal do COPE."""

from uuid import uuid4

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.router import api_v1_router
from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import ErroSegurancaGeoportal
from app.services.connectors import get_space_connector


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.APP_NAME,
        version="0.1.0",
        description="Backend do Geoportal do COPE — Etapa B1 (Fundação, PostGIS, RBAC/ABAC).",
        debug=settings.DEBUG,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def anexar_correlation_id(request: Request, call_next):
        correlation_id = request.headers.get("X-Correlation-Id", "").strip() or uuid4().hex
        request.state.correlation_id = correlation_id
        response = await call_next(request)
        response.headers["X-Correlation-Id"] = correlation_id
        return response

    @app.exception_handler(ErroSegurancaGeoportal)
    async def tratar_erro_seguranca(_: Request, exc: ErroSegurancaGeoportal) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_http,
            content={
                "codigo_erro": exc.codigo_erro,
                "mensagem": exc.mensagem,
            },
        )

    @app.get("/health", tags=["Operação"], summary="Saúde da API, PostGIS e conector")
    async def healthcheck(db: AsyncSession = Depends(get_db)):
        conector = get_space_connector(settings)
        status_conector = await conector.verificar_disponibilidade()
        try:
            postgis_version = (await db.execute(text("SELECT PostGIS_Version()"))).scalar_one()
        except Exception:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "degradado",
                    "banco_postgis": "indisponivel",
                    "conector": status_conector.model_dump(),
                },
            )
        return {
            "status": "ok",
            "ambiente": settings.APP_ENV,
            "auth_mode": settings.AUTH_MODE,
            "banco_postgis": "ok",
            "postgis_versao": str(postgis_version),
            "conector": status_conector.model_dump(),
        }

    app.include_router(api_v1_router, prefix=settings.API_V1_PREFIX)
    return app


app = create_app()
