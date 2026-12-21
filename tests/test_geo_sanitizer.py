"""Testes do sanitizador server-side de AOI (.geojson/.kml) e auditoria ETIR."""

import json
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import pytest

from app.api.deps import get_current_active_user
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.exceptions import (
    ArquivoGeoInvalidoError,
    ConteudoMaliciosoDetectadoError,
)
from app.main import app
from app.models.auditoria import AlertaSeguranca, DecisaoAuditoria, LogAuditoria, SeveridadeAlerta
from app.models.usuario import PerfilUsuario, StatusConta
from app.services.geo_sanitizer import sanitizar_bytes_aoi
from app.services.storage_service import (
    BucketRole,
    MockS3StorageBackend,
    get_storage_service,
    reset_mock_storage,
)
from tests.conftest import UsuarioFake


@dataclass
class _FakeResult:
    valor: Any = None

    def scalar_one_or_none(self) -> Any:
        return self.valor


@dataclass
class _FakeAsyncSession:
    adicionados: list[Any] = field(default_factory=list)
    commits: int = 0

    def add(self, obj: Any) -> None:
        self.adicionados.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None

    async def execute(self, *_args: Any, **_kwargs: Any) -> _FakeResult:
        return _FakeResult(None)

    @property
    def logs(self) -> list[LogAuditoria]:
        return [o for o in self.adicionados if isinstance(o, LogAuditoria)]

    @property
    def alertas(self) -> list[AlertaSeguranca]:
        return [o for o in self.adicionados if isinstance(o, AlertaSeguranca)]


def _geojson_brasilia_valido(*, com_z: bool = False, horario: bool = False) -> bytes:
    if horario:
        anel = [[-48.0, -16.0], [-48.0, -15.6], [-47.6, -15.6], [-47.6, -16.0], [-48.0, -16.0]]
    else:
        anel = [[-48.0, -16.0], [-47.6, -16.0], [-47.6, -15.6], [-48.0, -15.6], [-48.0, -16.0]]
    if com_z:
        anel = [[p[0], p[1], 1150.0] for p in anel]
    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"nome": "Área Brasília Sintética", "extra": "descartar"},
                "geometry": {"type": "Polygon", "coordinates": [anel]},
            }
        ],
    }
    return json.dumps(payload).encode("utf-8")


def _kml_valido_com_buraco() -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<kml xmlns="http://www.opengis.net/kml/2.2">'
        "<Document><Placemark><name>AOI Sintética</name>"
        "<Polygon>"
        "<outerBoundaryIs><LinearRing><coordinates>"
        "-48.0,-16.0,100 -47.5,-16.0,100 -47.5,-15.5,100 -48.0,-15.5,100 -48.0,-16.0,100"
        "</coordinates></LinearRing></outerBoundaryIs>"
        "<innerBoundaryIs><LinearRing><coordinates>"
        "-47.85,-15.85,100 -47.65,-15.85,100 -47.65,-15.65,100 -47.85,-15.65,100 -47.85,-15.85,100"
        "</coordinates></LinearRing></innerBoundaryIs>"
        "</Polygon></Placemark></Document></kml>"
    ).encode("utf-8")


@pytest.fixture
def ambiente_aoi():
    reset_mock_storage()
    sessao = _FakeAsyncSession()
    usuario = UsuarioFake(
        id=UUID("33333333-3333-4333-8333-333333333333"),
        email="solicitante.aoi@sintetico.cope.gov.br",
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
    )
    settings = Settings(APP_ENV="test", S3_STORAGE_MODE="mock", MAX_GEO_UPLOAD_MB=5)

    async def _override_db():
        yield sessao

    async def _override_user():
        return usuario

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_active_user] = _override_user
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        yield sessao, settings
    finally:
        app.dependency_overrides.clear()
        reset_mock_storage()


def test_sanitizar_geojson_valido_normaliza_z_e_orientacao_ccw() -> None:
    saida = sanitizar_bytes_aoi("brasilia.geojson", _geojson_brasilia_valido(com_z=True, horario=True))
    assert saida.formato_origem.value == "GEOJSON"
    assert saida.geometria["type"] == "Polygon"
    assert all(len(pt) == 2 for pt in saida.geometria["coordinates"][0])
    assert saida.area_km2_aprox > 0
    assert saida.num_vertices == 5
    assert any("Eixo Z" in aviso for aviso in saida.avisos_normalizacao)
    assert any("CCW" in aviso for aviso in saida.avisos_normalizacao)
    assert any("properties" in aviso for aviso in saida.avisos_normalizacao)


def test_sanitizar_kml_valido_com_buraco_e_sem_eixo_z() -> None:
    saida = sanitizar_bytes_aoi("area.kml", _kml_valido_com_buraco())
    assert saida.formato_origem.value == "KML"
    assert len(saida.geometria["coordinates"]) == 2
    assert saida.area_km2_aprox > 0


@pytest.mark.parametrize(
    ("nome", "conteudo", "categoria_esperada"),
    [
        (
            "xxe.kml",
            b'<?xml version="1.0"?><!DOCTYPE kml [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><kml>&xxe;</kml>',
            "TENTATIVA_XXE_KML",
        ),
        (
            "ssrf.kml",
            b'<kml><NetworkLink><Link><href>http://evil.internal/meta</href></Link></NetworkLink></kml>',
            "TENTATIVA_SSRF_KML_EXTERNO",
        ),
        (
            "xss.kml",
            b'<kml><Document><name>ok</name><description><![CDATA[<script>alert(1)</script>]]></description><Polygon/></Document></kml>',
            "TENTATIVA_XSS_GEO",
        ),
        (
            "proto.geojson",
            b'{"type":"Polygon","coordinates":[[[-48,-16],[-47,-16],[-47,-15],[-48,-15],[-48,-16]]],"meta":{"__proto__":{"polluted":true}}}',
            "TENTATIVA_PROTOTYPE_POLLUTION",
        ),
        (
            "constructor.geojson",
            b'{"type":"Feature","properties":{"constructor":{"prototype":{"x":1}}},"geometry":{"type":"Polygon","coordinates":[[[-48,-16],[-47,-16],[-47,-15],[-48,-15],[-48,-16]]]}}',
            "TENTATIVA_PROTOTYPE_POLLUTION",
        ),
        (
            "xss.geojson",
            b'{"type":"Feature","properties":{"obs":"<img src=x onerror=alert(1)>"},"geometry":{"type":"Polygon","coordinates":[[[-48,-16],[-47,-16],[-47,-15],[-48,-15],[-48,-16]]]}}',
            "TENTATIVA_XSS_GEO",
        ),
    ],
)
async def test_endpoint_aoi_bloqueia_payloads_maliciosos_e_gera_alerta_etir(
    ambiente_aoi,
    nome: str,
    conteudo: bytes,
    categoria_esperada: str,
) -> None:
    sessao, settings = ambiente_aoi
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/api/v1/aoi/validar",
            files={"arquivo": (nome, conteudo, "application/octet-stream")},
        )

    assert resp.status_code == 400
    assert resp.json()["codigo_erro"] == "CONTEUDO_GEO_MALICIOSO"
    assert len(sessao.logs) == 1
    assert sessao.logs[0].decisao == DecisaoAuditoria.NEGADO.value
    assert len(sessao.alertas) == 1
    assert sessao.alertas[0].severidade == SeveridadeAlerta.ALTA.value
    assert sessao.alertas[0].categoria_etir == categoria_esperada

    # Evidência maliciosa permanece retida na quarentena para análise ETIR.
    storage = get_storage_service(settings)
    assert isinstance(storage, MockS3StorageBackend)
    chave_retida = sessao.alertas[0].evidencias["chave_quarentena_retida"]
    assert storage.existe_objeto(BucketRole.QUARANTINE, chave_retida) is True


async def test_endpoint_aoi_rejeita_arquivo_acima_de_5mb(ambiente_aoi) -> None:
    sessao, _ = ambiente_aoi
    conteudo_grande = b"{" + (b" " * (5 * 1024 * 1024 + 1024)) + b"}"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/api/v1/aoi/validar",
            files={"arquivo": ("enorme.geojson", conteudo_grande, "application/geo+json")},
        )

    assert resp.status_code == 413
    assert resp.json()["codigo_erro"] == "LIMITE_UPLOAD_EXCEDIDO"
    assert sessao.alertas[0].severidade == SeveridadeAlerta.MEDIA.value
    assert sessao.alertas[0].categoria_etir == "VIOLACAO_LIMITE_UPLOAD_AOI"


@pytest.mark.parametrize(
    ("nome", "conteudo"),
    [
        ("quebrado.geojson", b'{"type": "Polygon",'),
        ("aberto.geojson", b'{"type":"Polygon","coordinates":[[[-48,-16],[-47,-16],[-47,-15],[-48,-15]]]}'),
        ("auto_intersec.geojson", b'{"type":"Polygon","coordinates":[[[-48,-16],[-47,-15],[-47,-16],[-48,-15],[-48,-16]]]}'),
        ("fora_wgs84.geojson", b'{"type":"Polygon","coordinates":[[[-200,-16],[-47,-16],[-47,-15],[-200,-15],[-200,-16]]]}'),
        ("extensao.txt", b'{"type":"Polygon","coordinates":[[[-48,-16],[-47,-16],[-47,-15],[-48,-15],[-48,-16]]]}'),
        ("crs_errado.geojson", b'{"type":"Polygon","crs":{"type":"name","properties":{"name":"EPSG:3857"}},"coordinates":[[[-48,-16],[-47,-16],[-47,-15],[-48,-15],[-48,-16]]]}'),
    ],
)
async def test_endpoint_aoi_rejeita_geometria_invalida_e_limpa_quarentena(
    ambiente_aoi,
    nome: str,
    conteudo: bytes,
) -> None:
    sessao, settings = ambiente_aoi
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/api/v1/aoi/validar",
            files={"arquivo": (nome, conteudo, "application/octet-stream")},
        )

    assert resp.status_code == 422
    assert resp.json()["codigo_erro"] == "ARQUIVO_GEO_INVALIDO"
    assert sessao.logs[0].decisao == DecisaoAuditoria.NEGADO.value
    assert sessao.alertas[0].severidade == SeveridadeAlerta.BAIXA.value

    storage = get_storage_service(settings)
    assert isinstance(storage, MockS3StorageBackend)
    assert len(storage._buckets[BucketRole.QUARANTINE]) == 0


async def test_endpoint_aoi_sucesso_remove_quarentena_e_audita_permitido(ambiente_aoi) -> None:
    sessao, settings = ambiente_aoi
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/api/v1/aoi/validar",
            files={"arquivo": ("valido.geojson", _geojson_brasilia_valido(), "application/geo+json")},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["geometria"]["type"] == "Polygon"
    assert body["area_km2_aprox"] > 0
    assert len(sessao.logs) == 1
    assert sessao.logs[0].decisao == DecisaoAuditoria.PERMITIDO.value
    assert len(sessao.alertas) == 0

    storage = get_storage_service(settings)
    assert isinstance(storage, MockS3StorageBackend)
    assert len(storage._buckets[BucketRole.QUARANTINE]) == 0


def test_sanitizador_funcoes_puras_lancam_excecoes_esperadas() -> None:
    with pytest.raises(ConteudoMaliciosoDetectadoError):
        sanitizar_bytes_aoi("x.kml", b"<!ENTITY a 'b'><kml></kml>")
    with pytest.raises(ArquivoGeoInvalidoError):
        sanitizar_bytes_aoi("vazio.geojson", b"")
