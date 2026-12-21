"""Testes do gatekeeper/proxy autenticado de tiles, quicklooks e info raster."""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import pytest

from app.api.deps import get_current_active_user
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.exceptions import ContaInativaOuBloqueadaError
from app.main import app
from app.models.auditoria import AlertaSeguranca, DecisaoAuditoria, LogAuditoria, SeveridadeAlerta
from app.models.cena_stac import ClassificacaoCena
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta
from app.services.storage_service import reset_mock_storage
from tests.conftest import CenaFake, UsuarioFake


@dataclass
class _FakeResult:
    valor: Any

    def scalar_one_or_none(self) -> Any:
        return self.valor


@dataclass
class _FakeTileSession:
    cenas: dict[UUID, CenaFake]
    adicionados: list[Any] = field(default_factory=list)

    def add(self, obj: Any) -> None:
        self.adicionados.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def execute(self, stmt: Any, *_args: Any, **_kwargs: Any) -> _FakeResult:
        params = stmt.compile().params
        alvo_id = next(iter(params.values()), None)
        return _FakeResult(self.cenas.get(alvo_id))

    @property
    def logs(self) -> list[LogAuditoria]:
        return [o for o in self.adicionados if isinstance(o, LogAuditoria)]

    @property
    def alertas(self) -> list[AlertaSeguranca]:
        return [o for o in self.adicionados if isinstance(o, AlertaSeguranca)]


@pytest.fixture
def ambiente_tiles(cena_aberta: CenaFake, cena_restrita: CenaFake):
    reset_mock_storage()
    sessao = _FakeTileSession(cenas={cena_aberta.id: cena_aberta, cena_restrita.id: cena_restrita})
    settings = Settings(
        APP_ENV="test",
        S3_STORAGE_MODE="mock",
        TITILER_MODE="mock",
        S3_ENDPOINT_URL="https://s3-secreto.zona2.local",
        TITILER_INTERNAL_URL="http://titiler-secreto.interno:8000",
    )
    estado = {"usuario": UsuarioFake(perfil=PerfilUsuario.ENGENHEIRO_COPE.value)}

    async def _override_db():
        yield sessao

    async def _override_user():
        u = estado["usuario"]
        if u.status_conta != StatusConta.ATIVA.value:
            raise ContaInativaOuBloqueadaError()
        return u

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_active_user] = _override_user
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        yield sessao, estado, settings
    finally:
        app.dependency_overrides.clear()
        reset_mock_storage()


async def test_proxy_entrega_png_e_info_sem_vazar_urls_internas(
    ambiente_tiles,
    cena_aberta: CenaFake,
    cena_restrita: CenaFake,
) -> None:
    sessao, estado, _ = ambiente_tiles
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # SOLICITANTE comum acessa cena ABERTA
        estado["usuario"] = UsuarioFake(perfil=PerfilUsuario.SOLICITANTE.value)
        r_tile = await client.get(f"/api/v1/tiles/{cena_aberta.id}/4/5/7.png")
        assert r_tile.status_code == 200
        assert r_tile.headers["content-type"] == "image/png"
        assert r_tile.content.startswith(b"\x89PNG\r\n\x1a\n")
        assert "private" in r_tile.headers["cache-control"]

        # ENGENHEIRO_COPE acessa cena RESTRITA com cache no-store
        estado["usuario"] = UsuarioFake(perfil=PerfilUsuario.ENGENHEIRO_COPE.value)
        r_rest = await client.get(f"/api/v1/tiles/{cena_restrita.id}/4/5/7.png")
        assert r_rest.status_code == 200
        assert r_rest.content.startswith(b"\x89PNG\r\n\x1a\n")
        assert "no-store" in r_rest.headers["cache-control"]

        # SOLICITANTE nominalmente autorizado acessa quicklook e info
        estado["usuario"] = UsuarioFake(
            perfil=PerfilUsuario.SOLICITANTE.value,
            cenas_restritas_autorizadas_ids=[cena_restrita.id],
        )
        r_ql = await client.get(f"/api/v1/tiles/{cena_restrita.id}/quicklook.png")
        assert r_ql.status_code == 200
        assert r_ql.content.startswith(b"\x89PNG\r\n\x1a\n")

        r_info = await client.get(f"/api/v1/tiles/{cena_restrita.id}/info")
        assert r_info.status_code == 200
        texto_info = r_info.text
        for segredo in ("titiler-secreto", "s3-secreto", "cog-restrita", "zona3://"):
            assert segredo not in texto_info
            assert segredo not in str(dict(r_info.headers))

    assert all(log.decisao == DecisaoAuditoria.PERMITIDO.value for log in sessao.logs)


async def test_admin_bloqueado_fail_closed_com_alerta_etir_em_tiles_restritos(
    ambiente_tiles,
    cena_restrita: CenaFake,
) -> None:
    sessao, estado, _ = ambiente_tiles
    # Mesmo com ID restrito injetado na lista, segregação de funções prevalece!
    estado["usuario"] = UsuarioFake(
        perfil=PerfilUsuario.ADMIN.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
        cenas_restritas_autorizadas_ids=[cena_restrita.id],
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for rota in (
            f"/api/v1/tiles/{cena_restrita.id}/4/5/7.png",
            f"/api/v1/tiles/{cena_restrita.id}/quicklook.png",
            f"/api/v1/tiles/{cena_restrita.id}/info",
        ):
            resp = await client.get(rota)
            assert resp.status_code == 403
            assert resp.json()["codigo_erro"] == "VIOLACAO_SEGREGACAO_ADMIN"

    assert len(sessao.logs) == 3
    assert all(log.decisao == DecisaoAuditoria.NEGADO.value for log in sessao.logs)
    assert len(sessao.alertas) == 3
    assert all(a.severidade == SeveridadeAlerta.ALTA.value for a in sessao.alertas)
    assert all(a.categoria_etir == "VIOLACAO_SEGREGACAO_FUNCOES_ADMIN" for a in sessao.alertas)


async def test_solicitante_nao_autorizado_descoberta_403_e_silencioso_404(
    ambiente_tiles,
    cena_restrita: CenaFake,
) -> None:
    sessao, estado, _ = ambiente_tiles
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        estado["usuario"] = UsuarioFake(
            perfil=PerfilUsuario.SOLICITANTE.value,
            escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
        )
        r_desc = await client.get(f"/api/v1/tiles/{cena_restrita.id}/4/5/7.png")
        assert r_desc.status_code == 403
        assert r_desc.json()["codigo_erro"] == "LIBERACAO_ACESSO_OBRIGATORIA"

        estado["usuario"] = UsuarioFake(
            perfil=PerfilUsuario.SOLICITANTE.value,
            escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
        )
        r_sil = await client.get(f"/api/v1/tiles/{cena_restrita.id}/4/5/7.png")
        assert r_sil.status_code == 404
        assert r_sil.json()["codigo_erro"] == "RECURSO_NAO_ENCONTRADO"

    categorias = [a.categoria_etir for a in sessao.alertas]
    assert "TENTATIVA_TILE_RESTRITO_SEM_LIBERACAO" in categorias
    assert "TENTATIVA_ACESSO_DIRETO_CENA_OCULTA" in categorias


@pytest.mark.parametrize("status_conta", [StatusConta.INATIVA.value, StatusConta.BLOQUEADA.value])
async def test_conta_inativa_ou_bloqueada_negada_em_tiles(
    ambiente_tiles,
    cena_aberta: CenaFake,
    status_conta: str,
) -> None:
    _, estado, _ = ambiente_tiles
    estado["usuario"] = UsuarioFake(
        perfil=PerfilUsuario.ENGENHEIRO_COPE.value,
        status_conta=status_conta,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get(f"/api/v1/tiles/{cena_aberta.id}/4/5/7.png")
        assert resp.status_code == 403


async def test_validacao_coordenadas_e_parametros_raster(
    ambiente_tiles,
    cena_aberta: CenaFake,
) -> None:
    _, estado, _ = ambiente_tiles
    estado["usuario"] = UsuarioFake(perfil=PerfilUsuario.SOLICITANTE.value)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        assert (await client.get(f"/api/v1/tiles/{cena_aberta.id}/25/0/0.png")).status_code == 400
        assert (await client.get(f"/api/v1/tiles/{cena_aberta.id}/2/99/0.png")).status_code == 400
        assert (await client.get(f"/api/v1/tiles/{cena_aberta.id}/2/1/1.png?bidx=abc")).status_code == 400
        assert (await client.get(f"/api/v1/tiles/{cena_aberta.id}/2/1/1.png?rescale=bad")).status_code == 400


async def test_erro_proxy_titiler_nao_vaza_url_interna_ou_presignada(
    monkeypatch,
    cena_restrita: CenaFake,
) -> None:
    reset_mock_storage()
    sessao = _FakeTileSession(cenas={cena_restrita.id: cena_restrita})
    settings_proxy = Settings(
        APP_ENV="test",
        S3_STORAGE_MODE="mock",
        TITILER_MODE="proxy",
        S3_ENDPOINT_URL="https://s3-secreto.zona2.local",
        TITILER_INTERNAL_URL="http://titiler-secreto.interno:8000",
    )
    usuario = UsuarioFake(perfil=PerfilUsuario.ENGENHEIRO_COPE.value)

    class _ClientErro:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, params=None):
            raise httpx.ConnectError(
                f"Falha em {url} com {params} e zona3://bruto/secreto",
            )

    from app.services.storage_service import BucketRole, _ObjetoMock, get_storage_service

    storage = get_storage_service(settings_proxy)
    storage._buckets[BucketRole.COG_RESTRITA][cena_restrita.cog_key] = _ObjetoMock(
        conteudo=b"II*\x00COG-TESTE",
        content_type="image/tiff",
    )
    RealAsyncClient = httpx.AsyncClient
    monkeypatch.setattr("app.services.tile_proxy_service.httpx.AsyncClient", _ClientErro)

    async def _override_db():
        yield sessao

    async def _override_user():
        return usuario

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_active_user] = _override_user
    app.dependency_overrides[get_settings] = lambda: settings_proxy
    try:
        transport = httpx.ASGITransport(app=app)
        async with RealAsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get(f"/api/v1/tiles/{cena_restrita.id}/4/5/7.png")
    finally:
        app.dependency_overrides.clear()
        reset_mock_storage()

    assert resp.status_code == 502
    assert resp.json()["codigo_erro"] == "SERVICO_TILES_INDISPONIVEL"
    for segredo in ("titiler-secreto", "s3-secreto", "cog-restrita", "zona3://", "X-Mock-Sig"):
        assert segredo not in resp.text
        assert segredo not in str(dict(resp.headers))
