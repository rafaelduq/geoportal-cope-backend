"""Testes de busca espacial STAC, compilação SQL PostGIS e prova anti-oracle."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from shapely.geometry import box, shape
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.main import app
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta, Usuario
from app.schemas.stac import StacSearchIn
from app.services.permissions import calcular_envelope_grade_05
from app.services.stac_catalog_service import construir_query_busca_cenas
from tests.conftest import CenaFake, UsuarioFake


@dataclass
class _SistemaFake:
    id: UUID
    codigo: str
    nome: str
    tipo_sensor: str
    operador: str = "COPE-DEV (Sintético)"
    polarizacoes_bandas_suportadas: list[str] = field(default_factory=lambda: ["VV", "VH"])
    resolucao_espacial_m: Decimal = Decimal("1.50")
    suporta_nova_coleta: bool = True
    ativo: bool = True


def _cenario_sintetico():
    sis_opt = _SistemaFake(
        id=UUID("aaaaaaaa-0000-4000-8000-000000000001"),
        codigo="COPE-OPT-BR1",
        nome="Missão Óptica Sintética BR1",
        tipo_sensor="OPTICO",
        polarizacoes_bandas_suportadas=["R", "G", "B", "NIR"],
        resolucao_espacial_m=Decimal("2.00"),
    )
    sis_sar = _SistemaFake(
        id=UUID("aaaaaaaa-0000-4000-8000-000000000002"),
        codigo="COPE-SAR-X1",
        nome="Missão SAR Sintética X1",
        tipo_sensor="SAR",
        polarizacoes_bandas_suportadas=["HH", "HV", "VV", "VH"],
        resolucao_espacial_m=Decimal("1.50"),
    )
    cena_aberta = CenaFake(
        id=UUID("11111111-1111-4111-8111-111111111111"),
        stac_id="SINTETICO-BR-DF-001",
        sistema_espacial_id=sis_opt.id,
        data_aquisicao=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
        bbox=[-48.08, -15.92, -47.72, -15.63],
        classificacao=ClassificacaoCena.ABERTA.value,
        origem_restricao=None,
        cog_bucket="cog-aberta",
        cog_key="optico/2026/11/sintetico_br_df_001.cog.tif",
        polarizacoes_disponiveis=["R", "G", "B", "NIR"],
        metadados_stac={"nuvens_pct": 8.2},
    )
    cena_aberta.sistema_espacial = sis_opt
    cena_aberta.bbox_grade_05, _ = calcular_envelope_grade_05(cena_aberta.bbox)

    cena_restrita = CenaFake(
        id=UUID("22222222-2222-4222-8222-222222222222"),
        stac_id="SINTETICO-BR-FN-R01",
        sistema_espacial_id=sis_sar.id,
        data_aquisicao=datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc),
        bbox=[-61.34, 2.13, -61.08, 2.38],
        classificacao=ClassificacaoCena.RESTRITA.value,
        origem_restricao="DEMANDA_OPERACIONAL_SINTETICA_01",
        cog_bucket="cog-restrita",
        cog_key="sar/2026/11/sintetico_br_fn_r01.cog.tif",
        polarizacoes_disponiveis=["HH", "HV", "VV", "VH"],
        metadados_stac={"nuvens_pct": 12.0},
    )
    cena_restrita.sistema_espacial = sis_sar
    cena_restrita.bbox_grade_05, _ = calcular_envelope_grade_05(cena_restrita.bbox)
    return [sis_opt, sis_sar], [cena_aberta, cena_restrita]


def test_compilacao_sql_postgis_silencioso_descoberta_e_anti_enumeracao() -> None:
    sil = UsuarioFake(
        perfil=PerfilUsuario.SOLICITANTE.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
    )
    desc = UsuarioFake(
        perfil=PerfilUsuario.SOLICITANTE.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
    )
    filtros = StacSearchIn(
        bbox=[-61.49, 2.01, -61.48, 2.02],
        stac_ids=["SINTETICO-BR-FN-R01"],
        polarizacoes=["VV"],
        nuvens_max_pct=20.0,
    )

    sql_sil = str(
        construir_query_busca_cenas(sil, filtros).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "ST_Intersects" in sql_sil
    where_sil = sql_sil.split("WHERE ", 1)[1]
    assert "envelope_grade_05" not in where_sil
    assert "cenas_stac.classificacao = 'ABERTA'" in where_sil
    assert "&&" in where_sil

    sql_desc = str(
        construir_query_busca_cenas(desc, filtros).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    where_desc = sql_desc.split("WHERE ", 1)[1]
    assert "ST_Intersects(cenas_stac.envelope_grade_05" in where_desc
    assert "cenas_stac.classificacao = 'ABERTA'" in where_desc
    assert "stac_id IN ('SINTETICO-BR-FN-R01')" in where_desc


class _FakeDbStac:
    def __init__(self, sistemas, cenas):
        self.sistemas = sistemas
        self.cenas = cenas
        self.logs = []

    def add(self, obj):
        self.logs.append(obj)

    async def flush(self):
        return None

    async def commit(self):
        return None

    async def execute(self, *_args, **_kwargs):
        class _R:
            def __init__(self, itens):
                self._itens = itens

            def scalars(self):
                return self

            def unique(self):
                return self

            def all(self):
                return self._itens

        return _R(self.sistemas)


def _filtrar_cenas_em_memoria(cenas, usuario, filtros: StacSearchIn):
    perfil = PerfilUsuario(usuario.perfil)
    escopo = EscopoDescobertaRestrita(usuario.escopo_descoberta_restrita)
    autorizadas = set(usuario.cenas_restritas_autorizadas_ids or [])

    geom_busca = None
    if filtros.bbox is not None:
        geom_busca = box(*filtros.bbox)
    elif filtros.intersects is not None:
        geom_busca = shape(filtros.intersects)

    saida = []
    for cena in cenas:
        eh_autorizada = (
            perfil == PerfilUsuario.ENGENHEIRO_COPE
            or cena.classificacao == ClassificacaoCena.ABERTA.value
            or (perfil == PerfilUsuario.SOLICITANTE and cena.id in autorizadas)
        )
        if not eh_autorizada and escopo == EscopoDescobertaRestrita.SILENCIOSO:
            continue
        if filtros.obter_stac_ids_normalizados():
            if not eh_autorizada or cena.stac_id not in filtros.obter_stac_ids_normalizados():
                continue
        if filtros.nuvens_max_pct is not None:
            nuvens = cena.metadados_stac.get("nuvens_pct")
            if not eh_autorizada or nuvens is None or nuvens > filtros.nuvens_max_pct:
                continue
        if filtros.obter_sistemas_normalizados():
            if cena.sistema_espacial.codigo.upper() not in filtros.obter_sistemas_normalizados():
                continue
        if geom_busca is not None:
            alvo = box(*cena.bbox) if eh_autorizada else box(*cena.bbox_grade_05)
            if not alvo.intersects(geom_busca):
                continue
        saida.append(cena)
    return saida


@pytest.mark.parametrize("usar_poligono", [False, True])
async def test_stac_search_anti_oracle_bbox_pequeno_e_intersects(
    monkeypatch,
    usar_poligono: bool,
) -> None:
    sistemas, cenas = _cenario_sintetico()
    cena_restrita = cenas[1]
    min_lon_05, min_lat_05 = cena_restrita.bbox_grade_05[0], cena_restrita.bbox_grade_05[1]

    # Dois alvos minúsculos (0,01° x 0,01°) na MESMA célula de 0,5°:
    # 1) dentro do bbox real da cena restrita
    # 2) no canto da grade de 0,5°, FORA do bbox real
    bbox_dentro_real = [-61.20, 2.20, -61.19, 2.21]
    bbox_canto_fora_real = [min_lon_05 + 0.01, min_lat_05 + 0.01, min_lon_05 + 0.02, min_lat_05 + 0.02]
    assert not box(*bbox_canto_fora_real).intersects(box(*cena_restrita.bbox))
    assert box(*bbox_canto_fora_real).intersects(box(*cena_restrita.bbox_grade_05))

    def _payload(bb: list[float]) -> dict[str, Any]:
        if usar_poligono:
            minx, miny, maxx, maxy = bb
            return {
                "intersects": {
                    "type": "Polygon",
                    "coordinates": [[[minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy], [minx, miny]]],
                }
            }
        return {"bbox": bb}

    from app.services import stac_catalog_service
    from app.services.permissions import projetar_cena_para_usuario

    async def _fake_executar(_db, usuario, filtros):
        encontradas = _filtrar_cenas_em_memoria(cenas, usuario, filtros)
        proj = [
            p
            for c in encontradas
            if (p := projetar_cena_para_usuario(
                usuario,
                c,
                sistema_codigo=c.sistema_espacial.codigo,
                tipo_sensor=c.sistema_espacial.tipo_sensor,
            )) is not None
        ]
        return len(proj), proj

    monkeypatch.setattr("app.api.v1.stac.executar_busca_cenas", _fake_executar)
    monkeypatch.setattr("app.api.v1.cenas.executar_busca_cenas", _fake_executar)

    db_fake = _FakeDbStac(sistemas, cenas)
    desc = UsuarioFake(
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
    )
    sil = UsuarioFake(
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
    )
    usuario_atual = {"u": desc}

    async def _override_db():
        yield db_fake

    async def _override_user():
        return usuario_atual["u"]

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_active_user] = _override_user
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_dentro = await client.post("/api/v1/stac/search", json=_payload(bbox_dentro_real))
            r_fora = await client.post("/api/v1/stac/search", json=_payload(bbox_canto_fora_real))
            assert r_dentro.status_code == 200
            assert r_fora.status_code == 200
            assert r_dentro.json()["itens"] == r_fora.json()["itens"]
            item = r_fora.json()["itens"][0]
            assert item["tipo_projecao"] == "DESCOBERTA_REGIONAL_05"
            assert "bbox" not in item
            assert "file_checksum_sha256" not in item
            assert "links_conteudo" not in item

            # Anti-enumeração via stac_ids
            r_enum = await client.post("/api/v1/stac/search", json={"stac_ids": ["SINTETICO-BR-FN-R01"]})
            assert r_enum.status_code == 200
            assert r_enum.json()["total"] == 0

            # Anti-enumeração via nuvens_max_pct
            r_nuvens = await client.post("/api/v1/stac/search", json={"nuvens_max_pct": 15.0})
            assert r_nuvens.status_code == 200
            assert all(i["classificacao"] == "ABERTA" for i in r_nuvens.json()["itens"])

            # SILENCIOSO: zero itens em ambos os bboxes
            usuario_atual["u"] = sil
            r_sil = await client.post("/api/v1/stac/search", json=_payload(bbox_dentro_real))
            assert r_sil.status_code == 200
            assert r_sil.json()["total"] == 0
            assert r_sil.json()["itens"] == []

            # Rejeita bbox + intersects simultâneos
            r_ambos = await client.post(
                "/api/v1/stac/search",
                json={
                    "bbox": bbox_dentro_real,
                    "intersects": _payload(bbox_dentro_real)["intersects"]
                    if usar_poligono
                    else {
                        "type": "Polygon",
                        "coordinates": [[[-61.2, 2.2], [-61.19, 2.2], [-61.19, 2.21], [-61.2, 2.21], [-61.2, 2.2]]],
                    },
                },
            )
            assert r_ambos.status_code == 400
    finally:
        app.dependency_overrides.clear()
        assert stac_catalog_service is not None


async def test_obter_cena_por_id_e_colecoes_dinamicas(monkeypatch) -> None:
    sistemas, cenas = _cenario_sintetico()
    cena_aberta, cena_restrita = cenas

    async def _fake_obter_por_id(_db, usuario, cena_id):
        from app.core.exceptions import RecursoNaoEncontradoError
        from app.services.permissions import projetar_cena_para_usuario

        alvo = next((c for c in cenas if c.id == cena_id), None)
        if alvo is None:
            raise RecursoNaoEncontradoError("Cena não encontrada.")
        proj = projetar_cena_para_usuario(
            usuario,
            alvo,
            sistema_codigo=alvo.sistema_espacial.codigo,
            tipo_sensor=alvo.sistema_espacial.tipo_sensor,
        )
        if proj is None:
            raise RecursoNaoEncontradoError("Cena não encontrada.")
        return alvo, proj

    async def _fake_colecoes(_db, usuario):
        from app.schemas.stac import StacCollectionOut

        sil = usuario.escopo_descoberta_restrita == EscopoDescobertaRestrita.SILENCIOSO.value and usuario.perfil != PerfilUsuario.ENGENHEIRO_COPE.value
        return [
            StacCollectionOut(
                id=s.codigo,
                sistema_espacial_id=s.id,
                titulo=s.nome,
                tipo_sensor=s.tipo_sensor,
                operador=s.operador,
                resolucao_espacial_m=s.resolucao_espacial_m,
                polarizacoes_bandas_suportadas=s.polarizacoes_bandas_suportadas,
                suporta_nova_coleta=s.suporta_nova_coleta,
                ativo=s.ativo,
                quantidade_cenas_visiveis=sum(
                    1
                    for c in cenas
                    if c.sistema_espacial_id == s.id and (not sil or c.classificacao == "ABERTA")
                ),
            )
            for s in sistemas
        ]

    monkeypatch.setattr("app.api.v1.cenas.obter_cena_projetada_por_id", _fake_obter_por_id)
    monkeypatch.setattr("app.api.v1.stac.listar_colecoes_stac", _fake_colecoes)

    db_fake = _FakeDbStac(sistemas, cenas)
    sil = UsuarioFake(
        perfil=PerfilUsuario.SOLICITANTE.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
    )
    eng = UsuarioFake(
        perfil=PerfilUsuario.ENGENHEIRO_COPE.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
    )
    usuario_atual = {"u": sil}

    async def _override_db():
        yield db_fake

    async def _override_user():
        return usuario_atual["u"]

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_active_user] = _override_user
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # SILENCIOSO: cena restrita retorna 404 indistinguível
            r_404 = await client.get(f"/api/v1/cenas/{cena_restrita.id}")
            assert r_404.status_code == 404

            # SILENCIOSO: contagem SAR oculta cena restrita
            r_col_sil = await client.get("/api/v1/stac/collections")
            assert r_col_sil.status_code == 200
            mapa_sil = {c["id"]: c["quantidade_cenas_visiveis"] for c in r_col_sil.json()}
            assert mapa_sil["COPE-OPT-BR1"] == 1
            assert mapa_sil["COPE-SAR-X1"] == 0

            # ENGENHEIRO_COPE: recebe projeção COMPLETA com links_conteudo do proxy
            usuario_atual["u"] = eng
            r_eng = await client.get(f"/api/v1/cenas/{cena_restrita.id}")
            assert r_eng.status_code == 200
            assert r_eng.json()["tipo_projecao"] == "COMPLETA"
            assert r_eng.json()["links_conteudo"]["quicklook"] == f"/api/v1/tiles/{cena_restrita.id}/quicklook.png"

            r_aberta = await client.get(f"/api/v1/cenas/{cena_aberta.id}")
            assert r_aberta.status_code == 200
            assert r_aberta.json()["tipo_projecao"] == "COMPLETA"
    finally:
        app.dependency_overrides.clear()


async def test_integracao_postgis_stac_search_e_collections(
    api_client: httpx.AsyncClient,
    postgis_session: AsyncSession,
) -> None:
    desc = (
        await postgis_session.execute(
            select(Usuario).where(Usuario.email == "solicitante.descoberta@sintetico.cope.gov.br")
        )
    ).scalar_one()
    cena_restrita = (
        await postgis_session.execute(
            select(CenaStac).where(CenaStac.classificacao == ClassificacaoCena.RESTRITA.value)
        )
    ).scalars().first()
    assert cena_restrita is not None

    min_lon_05, min_lat_05 = cena_restrita.bbox_grade_05[0], cena_restrita.bbox_grade_05[1]
    bbox_canto = [min_lon_05 + 0.01, min_lat_05 + 0.01, min_lon_05 + 0.02, min_lat_05 + 0.02]

    r_search = await api_client.post(
        "/api/v1/stac/search",
        headers={"X-Dev-User-Id": str(desc.id)},
        json={"bbox": bbox_canto, "classificacao": "RESTRITA"},
    )
    assert r_search.status_code == 200
    assert any(i["id"] == str(cena_restrita.id) for i in r_search.json()["itens"])

    r_col = await api_client.get(
        "/api/v1/stac/collections",
        headers={"X-Dev-User-Id": str(desc.id)},
    )
    assert r_col.status_code == 200
    assert len(r_col.json()) >= 3
