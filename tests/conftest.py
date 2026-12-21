"""Fixtures compartilhadas (unitárias sem banco e integração PostGIS real com skip explícito)."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.core.database import get_db
from app.main import app
from app.models.cena_stac import ClassificacaoCena
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta
from app.seed import executar_seed

MENSAGEM_SKIP_POSTGIS = (
    "PostGIS real inacessível em DATABASE_URL — suba o banco com "
    "'docker compose up -d db' ou configure DATABASE_URL para uma instância PostGIS ativa."
)


@dataclass
class UsuarioFake:
    """Objeto de usuário em memória para testes unitários puros sem banco."""

    id: UUID = field(default_factory=uuid4)
    email: str = "teste@sintetico.cope.gov.br"
    nome: str = "Usuário Sintético"
    organizacao: str = "COPE-TEST"
    perfil: str = PerfilUsuario.SOLICITANTE.value
    status_conta: str = StatusConta.ATIVA.value
    escopo_descoberta_restrita: str = EscopoDescobertaRestrita.SILENCIOSO.value
    cenas_restritas_autorizadas_ids: list[UUID] = field(default_factory=list)


@dataclass
class CenaFake:
    """Objeto de cena STAC em memória para testes unitários puros sem banco."""

    id: UUID = field(default_factory=uuid4)
    stac_id: str = "SINTETICO-TEST-001"
    sistema_espacial_id: UUID = field(default_factory=uuid4)
    data_aquisicao: datetime = field(
        default_factory=lambda: datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    )
    bbox: list[float] = field(default_factory=lambda: [-61.3412, 2.1345, -61.0876, 2.3891])
    geometria: Any = None
    classificacao: str = ClassificacaoCena.ABERTA.value
    origem_restricao: str | None = None
    cog_bucket: str = "cog-aberta"
    cog_key: str = "optico/2026/12/aberta_001.cog.tif"
    thumbnail_key: str | None = "thumbs/aberta_001.png"
    file_checksum_sha256: str = "a1b2c3d4e5f6" * 5 + "abcd"
    polarizacoes_disponiveis: list[str] = field(default_factory=lambda: ["VV", "VH"])
    tamanho_estimado_mb: Decimal = Decimal("250.50")
    metadados_stac: dict[str, Any] = field(default_factory=lambda: {"regiao": "Brasil (Sintético)"})
    referencia_bruta_zona3: str | None = "zona3://bruto/secreto/fn_r01.safe"


@pytest.fixture
def cena_aberta() -> CenaFake:
    return CenaFake(
        id=UUID("11111111-1111-4111-8111-111111111111"),
        stac_id="SINTETICO-ABERTA-DF-001",
        bbox=[-48.0811, -15.9222, -47.7233, -15.6344],
        classificacao=ClassificacaoCena.ABERTA.value,
        origem_restricao=None,
        cog_bucket="cog-aberta",
        cog_key="optico/2026/12/df_001.cog.tif",
        thumbnail_key="thumbs/df_001.png",
        file_checksum_sha256="1" * 64,
        referencia_bruta_zona3="zona3://bruto/aberta/df_001.tar",
    )


@pytest.fixture
def cena_restrita() -> CenaFake:
    return CenaFake(
        id=UUID("22222222-2222-4222-8222-222222222222"),
        stac_id="SINTETICO-RESTRITA-FN-001",
        bbox=[-61.3412, 2.1345, -61.0876, 2.3891],
        classificacao=ClassificacaoCena.RESTRITA.value,
        origem_restricao="OPERACAO_SINTETICA_CONFIDENCIAL",
        cog_bucket="cog-restrita",
        cog_key="sar/2026/12/fn_r01_sigilo.cog.tif",
        thumbnail_key="thumbs/restrita/fn_r01_sigilo.png",
        file_checksum_sha256="9f8e7d6c5b4a3210" * 4,
        referencia_bruta_zona3="zona3://bruto/restrita/fn_r01_sigilo.safe",
    )


@pytest_asyncio.fixture
async def postgis_session():
    """Fornece sessão real em PostGIS ou pula explicitamente se o banco estiver offline."""
    settings = get_settings()
    engine = create_async_engine(
        settings.DATABASE_URL,
        poolclass=NullPool,
        connect_args={"timeout": 2},
    )
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT PostGIS_Version()"))
    except Exception:
        await engine.dispose()
        pytest.skip(MENSAGEM_SKIP_POSTGIS)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        try:
            await executar_seed(session)
            yield session
        finally:
            await session.rollback()
    await engine.dispose()


@pytest_asyncio.fixture
async def api_client(postgis_session: AsyncSession):
    """Cliente HTTP assíncrono ligado à aplicação FastAPI usando PostGIS real."""

    async def _override_get_db():
        yield postgis_session

    app.dependency_overrides[get_db] = _override_get_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client
    app.dependency_overrides.clear()
