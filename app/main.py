"""Ponto de entrada FastAPI do Geoportal do COPE."""

from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.router import api_v1_router
from app.core.config import get_settings
from app.core.database import engine, get_db
from app.core.exceptions import ErroSegurancaGeoportal
from app.core.http_client import encerrar_http_client, iniciar_http_client
from app.services.connectors import get_space_connector
from app.services.storage_service import get_storage_service


def create_app() -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await iniciar_http_client(settings.TITILER_TIMEOUT_SECONDS)
        try:
            yield
        finally:
            await encerrar_http_client()
            await engine.dispose()

    app = FastAPI(
        title=settings.APP_NAME,
        version="0.4.0",
        description=(
            "Backend do Geoportal do COPE — Etapa B4 "
            "(Motor de Entregas Otimizadas SAR/Óptico com Staging TTL, Detecção de Picos, "
            "Console ADMIN, Higiene de Contas, Reclassificação Segura e Exportação ETIR)."
        ),
        debug=settings.DEBUG,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "X-Correlation-Id",
            "X-Content-SHA256",
            "X-Marca-Dagua-Rastreio",
            "Content-Range",
            "Accept-Ranges",
        ],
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
            headers=exc.headers,
        )

    @app.get("/health", tags=["Operação"], summary="Saúde da API, PostGIS, conector e storage S3")
    async def healthcheck(db: AsyncSession = Depends(get_db)):
        conector = get_space_connector(settings)
        status_conector = await conector.verificar_disponibilidade()
        storage = get_storage_service(settings)
        status_storage = await storage.verificar_saude()
        try:
            postgis_version = (await db.execute(text("SELECT PostGIS_Version()"))).scalar_one()
        except Exception:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "degradado",
                    "banco_postgis": "indisponivel",
                    "conector": status_conector.model_dump(),
                    "storage_s3": status_storage,
                },
            )
        return {
            "status": "ok",
            "ambiente": settings.APP_ENV,
            "auth_mode": settings.AUTH_MODE,
            "banco_postgis": "ok",
            "postgis_versao": str(postgis_version),
            "conector": status_conector.model_dump(),
            "storage_s3": status_storage,
        }

    app.include_router(api_v1_router, prefix=settings.API_V1_PREFIX)
    return app


app = create_app()
