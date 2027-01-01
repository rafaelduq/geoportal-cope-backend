"""Testes de antiduplicidade espacial segura, anti-oracle, checagem extra e isolamento de pedidos."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from shapely.geometry import box, shape
from sqlalchemy.dialects import postgresql

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.main import app
from app.models.auditoria import DecisaoAuditoria, LogAuditoria
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.pedido_imageamento import ModalidadePedido, PedidoImageamento, StatusPedido
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta, Usuario
from app.services.pedido_service import construir_query_cobertura_oculta
from app.services.permissions import calcular_envelope_grade_05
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


class _FakeResult:
    def __init__(self, itens: list[Any], scalar_val: Any = None):
        self._itens = itens
        self._scalar_val = scalar_val

    def unique(self):
        return self

    def scalars(self):
        return self

    def all(self):
        return self._itens

    def scalar_one(self):
        if self._scalar_val is not None:
            return self._scalar_val
        return self._itens[0]

    def scalar_one_or_none(self):
        return self._itens[0] if self._itens else None


class _FakeDbPedidos:
    def __init__(
        self,
        *,
        sistemas: list[Any],
        cenas: list[Any],
        usuarios: list[Any] | None = None,
        pedidos: list[Any] | None = None,
    ) -> None:
        self.sistemas = list(sistemas)
        self.cenas = list(cenas)
        self.usuarios = list(usuarios or [])
        self.pedidos = list(pedidos or [])
        self.logs: list[LogAuditoria] = []
        self.commits = 0

    def add(self, obj: Any) -> None:
        if isinstance(obj, LogAuditoria):
            self.logs.append(obj)
        elif isinstance(obj, PedidoImageamento):
            self.pedidos.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def execute(self, stmt: Any) -> _FakeResult:
        sql_txt = str(stmt)
        if "count(" in sql_txt.lower():
            itens = self._filtrar_pedidos(stmt)
            return _FakeResult([], scalar_val=len(itens))
        if "FROM cenas_stac" in sql_txt:
            return _FakeResult(self._filtrar_cenas(stmt))
        if "FROM sistemas_espaciais" in sql_txt:
            return _FakeResult(self._filtrar_sistemas(stmt))
        if "FROM pedidos_imageamento" in sql_txt:
            return _FakeResult(self._filtrar_pedidos(stmt))
        if "FROM usuarios" in sql_txt:
            return _FakeResult(self._filtrar_usuarios(stmt))
        return _FakeResult([])

    @staticmethod
    def _extrair_parametros(stmt: Any) -> dict[str, Any]:
        compiled = stmt.compile(dialect=postgresql.dialect())
        return dict(compiled.params)

    def _filtrar_cenas(self, stmt: Any) -> list[Any]:
        params = self._extrair_parametros(stmt)
        for val in params.values():
            if isinstance(val, UUID):
                return [c for c in self.cenas if c.id == val]
        # Se houver filtro de WKT (ST_GeomFromWKT), aplica interseção espacial real em memória
        geom_busca = None
        for chave, val in params.items():
            if isinstance(val, str) and val.upper().startswith("POLYGON"):
                from shapely import wkt

                geom_busca = wkt.loads(val)
                break
        sql_txt = str(stmt)
        saida = []
        for c in self.cenas:
            if "cenas_stac.classificacao = :classificacao_1" in sql_txt and params.get("classificacao_1") == "RESTRITA":
                if c.classificacao != "RESTRITA":
                    continue
            if geom_busca is not None:
                alvo = (
                    box(*c.bbox_grade_05)
                    if ("envelope_grade_05" in sql_txt and c.classificacao == "RESTRITA")
                    else box(*c.bbox)
                )
                if not alvo.intersects(geom_busca):
                    continue
            saida.append(c)
        return saida

    def _filtrar_sistemas(self, stmt: Any) -> list[Any]:
        params = self._extrair_parametros(stmt)
        for val in params.values():
            if isinstance(val, UUID):
                return [s for s in self.sistemas if s.id == val]
        return list(self.sistemas)

    def _filtrar_usuarios(self, stmt: Any) -> list[Any]:
        params = self._extrair_parametros(stmt)
        for val in params.values():
            if isinstance(val, UUID):
                return [u for u in self.usuarios if u.id == val]
        return list(self.usuarios)

    def _filtrar_pedidos(self, stmt: Any) -> list[Any]:
        params = self._extrair_parametros(stmt)
        sql_txt = str(stmt)
        itens = list(self.pedidos)
        if "pedidos_imageamento.id =" in sql_txt:
            for k, v in params.items():
                if k.startswith("id_") and isinstance(v, UUID):
                    itens = [p for p in itens if p.id == v]
        if "pedidos_imageamento.solicitante_id =" in sql_txt:
            for k, v in params.items():
                if k.startswith("solicitante_id_") and isinstance(v, UUID):
                    itens = [p for p in itens if p.solicitante_id == v]
        return itens


def _montar_cenario():
    sis_opt = _SistemaFake(
        id=UUID("aaaaaaaa-0000-4000-8000-000000000001"),
        codigo="COPE-OPT-BR1",
        nome="Missão Óptica Sintética BR1",
        tipo_sensor="OPTICO",
    )
    sis_sar = _SistemaFake(
        id=UUID("aaaaaaaa-0000-4000-8000-000000000002"),
        codigo="COPE-SAR-X1",
        nome="Missão SAR Sintética X1",
        tipo_sensor="SAR",
    )
    cena_aberta = CenaFake(
        id=UUID("11111111-1111-4111-8111-111111111111"),
        stac_id="SINTETICO-BR-DF-001",
        sistema_espacial_id=sis_opt.id,
        bbox=[-48.08, -15.92, -47.72, -15.63],
        classificacao=ClassificacaoCena.ABERTA.value,
        origem_restricao=None,
        cog_bucket="cog-aberta",
    )
    cena_aberta.sistema_espacial = sis_opt
    cena_aberta.bbox_grade_05, _ = calcular_envelope_grade_05(cena_aberta.bbox)

    cena_restrita = CenaFake(
        id=UUID("22222222-2222-4222-8222-222222222222"),
        stac_id="SINTETICO-BR-FN-R01",
        sistema_espacial_id=sis_sar.id,
        bbox=[-61.34, 2.13, -61.08, 2.38],
        classificacao=ClassificacaoCena.RESTRITA.value,
        origem_restricao="DEMANDA_OPERACIONAL_SINTETICA_01",
        cog_bucket="cog-restrita",
    )
    cena_restrita.sistema_espacial = sis_sar
    cena_restrita.bbox_grade_05, _ = calcular_envelope_grade_05(cena_restrita.bbox)
    return [sis_opt, sis_sar], [cena_aberta, cena_restrita]


def _poligono_bbox(bb: list[float]) -> dict[str, Any]:
    minx, miny, maxx, maxy = bb
    return {
        "type": "Polygon",
        "coordinates": [[[minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy], [minx, miny]]],
    }


def test_compilacao_sql_postgis_cobertura_oculta() -> None:
    sil = UsuarioFake(
        perfil=PerfilUsuario.SOLICITANTE.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
        cenas_restritas_autorizadas_ids=[UUID("33333333-3333-4333-8333-333333333333")],
    )
    aoi = _poligono_bbox([-61.30, 2.15, -61.10, 2.35])
    sql = str(
        construir_query_cobertura_oculta(sil, aoi).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "cenas_stac.classificacao = 'RESTRITA'" in sql
    assert "ST_Intersects" in sql
    assert "NOT IN" in sql


async def test_antiduplicidade_segura_silencioso_descoberta_e_isolamento(monkeypatch) -> None:
    sistemas, cenas = _montar_cenario()
    cena_aberta, cena_restrita = cenas

    sil_a = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000001"),
        email="sil.a@sintetico.cope.gov.br",
        organizacao="Unidade Alpha",
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
    )
    sil_b = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000002"),
        email="sil.b@sintetico.cope.gov.br",
        organizacao="Unidade Beta",
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
    )
    desc = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000003"),
        email="desc@sintetico.cope.gov.br",
        organizacao="Unidade Gama",
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
    )
    admin = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000004"),
        email="admin@sintetico.cope.gov.br",
        perfil=PerfilUsuario.ADMIN.value,
        status_conta=StatusConta.ATIVA.value,
    )

    db_fake = _FakeDbPedidos(sistemas=sistemas, cenas=cenas, usuarios=[sil_a, sil_b, desc, admin])
    usuario_atual = {"u": sil_a}

    # Simula resultado PostGIS fidedigno para verificar_acervo usando os filtros anti-oracle
    from app.services import pedido_service
    from app.services.permissions import projetar_cena_para_usuario

    async def _fake_detectar(_db, usuario, geom_json):
        poly = shape(geom_json)
        return [
            c
            for c in cenas
            if c.classificacao == "RESTRITA"
            and c.id not in set(usuario.cenas_restritas_autorizadas_ids or [])
            and box(*c.bbox).intersects(poly)
        ]

    monkeypatch.setattr(pedido_service, "detectar_cenas_restritas_ocultas_postgis", _fake_detectar)

    # Intercepta execução de query de busca para respeitar anti-oracle em memória
    orig_execute = db_fake.execute

    async def _execute_com_anti_oracle(stmt):
        sql_txt = str(stmt)
        if "FROM cenas_stac JOIN sistemas_espaciais" in sql_txt:
            params = db_fake._extrair_parametros(stmt)
            geom_wkt = None
            for val in params.values():
                if isinstance(val, str) and val.upper().startswith("POLYGON"):
                    from shapely import wkt

                    geom_wkt = wkt.loads(val)
                    break
            u = usuario_atual["u"]
            encontradas = []
            for c in cenas:
                autorizada = (
                    c.classificacao == "ABERTA"
                    or c.id in set(u.cenas_restritas_autorizadas_ids or [])
                    or u.perfil == PerfilUsuario.ENGENHEIRO_COPE.value
                )
                if not autorizada:
                    continue
                if geom_wkt is not None:
                    if not box(*c.bbox).intersects(geom_wkt):
                        continue
                encontradas.append(c)
            return _FakeResult(encontradas)
        return await orig_execute(stmt)

    db_fake.execute = _execute_com_anti_oracle  # type: ignore[method-assign]

    async def _override_db():
        yield db_fake

    async def _override_user():
        return usuario_atual["u"]

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_active_user] = _override_user

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1) Cena ABERTA -> recomenda ATENDIMENTO_ACERVO
            r_aberta = await client.post(
                "/api/v1/pedidos/verificar-acervo",
                json={"geometria_aoi": _poligono_bbox([-48.0, -15.9, -47.8, -15.7])},
            )
            assert r_aberta.status_code == 200
            assert r_aberta.json()["modalidade_recomendada"] == "ATENDIMENTO_ACERVO"
            assert r_aberta.json()["cenas_acessiveis"][0]["id"] == str(cena_aberta.id)

            # 2) DESCOBERTA_LIBERACAO também tem zero-leak sobre cena RESTRITA não autorizada
            min_lon_05, min_lat_05 = cena_restrita.bbox_grade_05[0], cena_restrita.bbox_grade_05[1]
            aoi_dentro_real = _poligono_bbox([-61.20, 2.20, -61.19, 2.21])
            aoi_canto_fora_real = _poligono_bbox(
                [min_lon_05 + 0.01, min_lat_05 + 0.01, min_lon_05 + 0.02, min_lat_05 + 0.02]
            )
            aoi_vazia = _poligono_bbox([-52.0, -10.0, -51.9, -9.9])
            usuario_atual["u"] = desc
            r_d1 = await client.post("/api/v1/pedidos/verificar-acervo", json={"geometria_aoi": aoi_dentro_real})
            r_d2 = await client.post("/api/v1/pedidos/verificar-acervo", json={"geometria_aoi": aoi_canto_fora_real})
            r_d_vazia = await client.post("/api/v1/pedidos/verificar-acervo", json={"geometria_aoi": aoi_vazia})
            assert r_d1.status_code == 200
            assert r_d2.status_code == 200
            assert r_d_vazia.status_code == 200
            assert r_d1.json()["modalidade_recomendada"] == "NOVA_COLETA"
            assert r_d1.json()["cenas_acessiveis"] == []
            assert r_d1.json()["cenas_restritas_descoberta"] == []
            assert r_d2.json()["cenas_restritas_descoberta"] == []
            assert r_d1.json()["mensagem_ptbr"] == r_d_vazia.json()["mensagem_ptbr"]

            # 3) SILENCIOSO: mesma AOI sobre cena RESTRITA vs AOI vazia -> resposta indistinguível
            usuario_atual["u"] = sil_a
            r_sil_restrita = await client.post("/api/v1/pedidos/verificar-acervo", json={"geometria_aoi": aoi_dentro_real})
            r_sil_vazia = await client.post(
                "/api/v1/pedidos/verificar-acervo",
                json={"geometria_aoi": aoi_vazia},
            )
            assert r_sil_restrita.status_code == 200
            assert r_sil_vazia.status_code == 200
            assert r_sil_restrita.json()["modalidade_recomendada"] == "NOVA_COLETA"
            assert r_sil_restrita.json()["cenas_acessiveis"] == []
            assert r_sil_restrita.json()["cenas_restritas_descoberta"] == []
            assert r_sil_restrita.json()["mensagem_ptbr"] == r_sil_vazia.json()["mensagem_ptbr"]

            # 4) SILENCIOSO abre NOVA_COLETA normalmente; servidor sinaliza internamente sem vazar
            agora = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
            r_criar = await client.post(
                "/api/v1/pedidos",
                json={
                    "modalidade": "NOVA_COLETA",
                    "sistema_espacial_id": str(sistemas[1].id),
                    "geometria_aoi": _poligono_bbox([-61.25, 2.18, -61.15, 2.28]),
                    "janela_inicio": agora.isoformat(),
                    "janela_fim": (agora + timedelta(days=3)).isoformat(),
                    "prioridade": "ALTA",
                    "finalidade": "Monitoramento territorial sintético",
                    "justificativa": "Necessidade de imagem SAR recente sobre a região norte.",
                },
            )
            assert r_criar.status_code == 201
            body_criado = r_criar.json()
            assert body_criado["status"] == "SOLICITADO"
            assert body_criado["status_stapi"] == "received"
            assert "possui_cobertura_acervo_oculta" not in body_criado
            assert "ordem_externa_zona3_id" not in body_criado
            assert len(body_criado["historico"]) == 1

            # Verifica que no banco interno o flag e a nota oculta foram gravados
            pedido_db = db_fake.pedidos[-1]
            assert pedido_db.possui_cobertura_acervo_oculta is True
            assert len(pedido_db.historico) == 2
            assert pedido_db.historico[1]["visivel_solicitante"] is False

            # 5) Isolamento estrito em GET /api/v1/pedidos e GET /api/v1/pedidos/{id}
            r_lista_a = await client.get("/api/v1/pedidos")
            assert r_lista_a.status_code == 200
            assert r_lista_a.json()["total"] == 1
            assert "possui_cobertura_acervo_oculta" not in r_lista_a.json()["itens"][0]

            usuario_atual["u"] = sil_b
            r_lista_b = await client.get("/api/v1/pedidos")
            assert r_lista_b.status_code == 200
            assert r_lista_b.json()["total"] == 0

            r_detalhe_cruzado = await client.get(f"/api/v1/pedidos/{pedido_db.id}")
            assert r_detalhe_cruzado.status_code == 404
            assert any(
                log.acao == "PEDIDO_OBTER" and log.decisao == DecisaoAuditoria.NEGADO.value
                for log in db_fake.logs
            )

            # 6) Checagem extra aprovada: ATENDIMENTO_ACERVO em cena RESTRITA sem autorização
            usuario_atual["u"] = sil_a
            r_extra_sil = await client.post(
                "/api/v1/pedidos",
                json={
                    "modalidade": "ATENDIMENTO_ACERVO",
                    "cena_stac_id": str(cena_restrita.id),
                    "justificativa": "Tentativa direta de atendimento com UUID restrito.",
                },
            )
            assert r_extra_sil.status_code == 404
            assert r_extra_sil.json()["codigo_erro"] == "RECURSO_NAO_ENCONTRADO"
            assert db_fake.logs[-1].decisao == DecisaoAuditoria.NEGADO.value

            usuario_atual["u"] = desc
            r_extra_desc = await client.post(
                "/api/v1/pedidos",
                json={
                    "modalidade": "ATENDIMENTO_ACERVO",
                    "cena_stac_id": str(cena_restrita.id),
                    "justificativa": "Tentativa de atendimento antes da liberação formal.",
                },
            )
            assert r_extra_desc.status_code == 404
            assert r_extra_desc.json()["codigo_erro"] == "RECURSO_NAO_ENCONTRADO"
            assert db_fake.logs[-1].decisao == DecisaoAuditoria.NEGADO.value

            r_extra_lib = await client.post(
                "/api/v1/pedidos",
                json={
                    "modalidade": "LIBERACAO_ACESSO",
                    "cena_stac_id": str(cena_restrita.id),
                    "justificativa": "Tentativa de enumeração via LIBERACAO_ACESSO.",
                },
            )
            assert r_extra_lib.status_code == 404
            assert r_extra_lib.json()["codigo_erro"] == "RECURSO_NAO_ENCONTRADO"
            assert db_fake.logs[-1].decisao == DecisaoAuditoria.NEGADO.value

            # 7) ADMIN bloqueado de abrir pedido por segregação de funções
            usuario_atual["u"] = admin
            r_admin = await client.post(
                "/api/v1/pedidos",
                json={
                    "modalidade": "ATENDIMENTO_ACERVO",
                    "cena_stac_id": str(cena_aberta.id),
                    "justificativa": "Administrador tentando abrir pedido operacional.",
                },
            )
            assert r_admin.status_code == 403
            assert r_admin.json()["codigo_erro"] == "VIOLACAO_SEGREGACAO_ADMIN"
    finally:
        app.dependency_overrides.clear()
        assert projetar_cena_para_usuario is not None
