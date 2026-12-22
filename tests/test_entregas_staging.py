"""Testes da Etapa B4: Motor de Entregas Otimizadas, Staging TTL, Range 206 e Detecção de Pico."""

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.dialects import postgresql
import httpx

from app.api.deps import get_current_active_user
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.main import app
from app.models.auditoria import AlertaSeguranca, DecisaoAuditoria, LogAuditoria
from app.models.cena_stac import ClassificacaoCena
from app.models.job_entrega import JobEntrega, ModoEntrega, PerfilEntrega, StatusJobEntrega
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta
from app.services.entrega_service import calcular_estimativa_entrega
from app.services.storage_service import BucketRole, MockS3StorageBackend, get_storage_service, reset_mock_storage
from tests.conftest import CenaFake, UsuarioFake


@dataclass
class _SistemaFake:
    id: UUID
    codigo: str
    tipo_sensor: str


class _FakeResult:
    def __init__(self, itens: list[Any], scalar_val: Any = None):
        self._itens = itens
        self._scalar_val = scalar_val

    def scalars(self):
        return self

    def all(self):
        return self._itens

    def scalar_one(self):
        return self._scalar_val if self._scalar_val is not None else self._itens[0]

    def scalar_one_or_none(self):
        return self._itens[0] if self._itens else None


class _FakeDbEntregas:
    def __init__(self, *, cenas: list[Any], usuarios: list[Any]) -> None:
        self.cenas = list(cenas)
        self.usuarios = list(usuarios)
        self.jobs: list[JobEntrega] = []
        self.logs: list[LogAuditoria] = []
        self.alertas: list[AlertaSeguranca] = []
        self.commits = 0

    def add(self, obj: Any) -> None:
        if isinstance(obj, JobEntrega):
            self.jobs.append(obj)
        elif isinstance(obj, LogAuditoria):
            self.logs.append(obj)
        elif isinstance(obj, AlertaSeguranca):
            self.alertas.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def execute(self, stmt: Any) -> _FakeResult:
        sql_txt = str(stmt)
        params = dict(stmt.compile(dialect=postgresql.dialect()).params)

        if "FROM cenas_stac" in sql_txt:
            for v in params.values():
                if isinstance(v, UUID):
                    return _FakeResult([c for c in self.cenas if c.id == v])
            return _FakeResult(self.cenas)

        if "FROM jobs_entrega" in sql_txt:
            if "count(" in sql_txt.lower():
                filtrados = list(self.jobs)
                for k, v in params.items():
                    if "solicitante_id" in k and isinstance(v, UUID):
                        filtrados = [j for j in filtrados if j.solicitante_id == v]
                    elif "status" in k and isinstance(v, str):
                        filtrados = [j for j in filtrados if j.status == v]
                return _FakeResult([], scalar_val=len(filtrados))
            for k, v in params.items():
                if k.startswith("id_") and isinstance(v, UUID):
                    return _FakeResult([j for j in self.jobs if j.id == v])
            filtrados = list(self.jobs)
            for k, v in params.items():
                if "solicitante_id" in k and isinstance(v, UUID):
                    filtrados = [j for j in filtrados if j.solicitante_id == v]
                elif "status" in k and isinstance(v, str):
                    filtrados = [j for j in filtrados if j.status == v]
            filtrados.sort(key=lambda j: j.criado_em, reverse=True)
            return _FakeResult(filtrados)

        if "FROM logs_auditoria" in sql_txt:
            filtrados = list(self.logs)
            for k, v in params.items():
                if "usuario_id" in k and isinstance(v, UUID):
                    filtrados = [l for l in filtrados if l.usuario_id == v]
                elif "ocorrido_em" in k and isinstance(v, datetime):
                    filtrados = [l for l in filtrados if l.ocorrido_em >= v]
                elif "decisao" in k and isinstance(v, str):
                    filtrados = [l for l in filtrados if l.decisao == v]
            filtrados = [l for l in filtrados if l.acao in {"ENTREGA_CRIAR_JOB", "ENTREGA_DOWNLOAD"}]
            filtrados.sort(key=lambda l: l.ocorrido_em, reverse=True)
            return _FakeResult(filtrados)

        return _FakeResult([])


def _settings_teste(**overrides) -> Settings:
    base = dict(
        APP_ENV="test",
        S3_STORAGE_MODE="mock",
        TITILER_MODE="mock",
        OPERATIONAL_CONNECTOR_MODE="mock",
        DELIVERY_EXECUTOR_MODE="inline",
        STAGING_TTL_HOURS=48,
        EXTRACTION_SPIKE_WINDOW_MINUTES=10,
        EXTRACTION_SPIKE_MAX_JOBS=3,
    )
    base.update(overrides)
    return Settings(**base)


def test_calculo_economia_banda_sar_polarizacoes_e_clip_and_ship() -> None:
    sis_sar = _SistemaFake(
        id=UUID("aaaaaaaa-0000-4000-8000-000000000002"),
        codigo="COPE-SAR-X1",
        tipo_sensor="SAR",
    )
    cena = CenaFake(
        id=UUID("33333333-3333-4333-8333-333333333333"),
        stac_id="SINTETICO-SAR-CALC",
        sistema_espacial_id=sis_sar.id,
        bbox=[-60.0, -4.0, -59.0, -3.0],
        classificacao=ClassificacaoCena.ABERTA.value,
        polarizacoes_disponiveis=["HH", "HV", "VV", "VH"],
        tamanho_estimado_mb=Decimal("200.00"),
    )
    cena.sistema_espacial = sis_sar

    # Técnico completo sem recorte = referência bruta (3,2x COG = 640 MB, 0% economia)
    est_slc, _ = calcular_estimativa_entrega(
        cena=cena,
        perfil_entrega=PerfilEntrega.TECNICO_COMPLETO_SLC,
        modo_entrega=ModoEntrega.DOWNLOAD_COMPLETO,
        polarizacoes_selecionadas=None,
        geometria_aoi=None,
    )
    assert est_slc.tamanho_original_referencia_mb == Decimal("640.00")
    assert est_slc.tamanho_estimado_mb == Decimal("640.00")
    assert est_slc.economia_banda_pct == Decimal("0.00")

    # Operacional COG 16-bit + 2 de 4 polarizações + AOI de 25% da cena
    aoi_quarto = {
        "type": "Polygon",
        "coordinates": [[[-60.0, -4.0], [-59.5, -4.0], [-59.5, -3.5], [-60.0, -3.5], [-60.0, -4.0]]],
    }
    est_cog, geom_limpa = calcular_estimativa_entrega(
        cena=cena,
        perfil_entrega=PerfilEntrega.OPERACIONAL_COG_16BIT,
        modo_entrega=ModoEntrega.CLIP_AND_SHIP,
        polarizacoes_selecionadas=["vv", "vh"],
        geometria_aoi=aoi_quarto,
    )
    assert geom_limpa is not None
    assert est_cog.polarizacoes_selecionadas == ["VV", "VH"]
    assert est_cog.fator_polarizacoes == 0.5
    assert est_cog.fator_recorte_aoi == 0.25
    assert est_cog.tamanho_estimado_mb == Decimal("25.00")
    assert est_cog.economia_banda_pct == Decimal("96.09")


async def test_segregacao_admin_isolamento_solicitantes_zona2_zona3_range_e_ttl() -> None:
    reset_mock_storage()
    cfg = _settings_teste()

    sis_sar = _SistemaFake(
        id=UUID("aaaaaaaa-0000-4000-8000-000000000002"),
        codigo="COPE-SAR-X1",
        tipo_sensor="SAR",
    )
    cena_aberta = CenaFake(
        id=UUID("11111111-1111-4111-8111-111111111111"),
        stac_id="SINTETICO-BR-AM-002",
        sistema_espacial_id=sis_sar.id,
        bbox=[-60.35, -3.28, -59.82, -2.91],
        classificacao=ClassificacaoCena.ABERTA.value,
        origem_restricao=None,
        cog_bucket="cog-aberta",
        cog_key="sar/2026/11/sintetico_br_am_002.cog.tif",
        polarizacoes_disponiveis=["VV", "VH"],
        tamanho_estimado_mb=Decimal("210.80"),
        referencia_bruta_zona3="zona3://bruto/sintetico/br_am_002.safe",
    )
    cena_aberta.sistema_espacial = sis_sar

    cena_restrita = CenaFake(
        id=UUID("22222222-2222-4222-8222-222222222222"),
        stac_id="SINTETICO-BR-FN-R01",
        sistema_espacial_id=sis_sar.id,
        bbox=[-61.34, 2.13, -61.08, 2.38],
        classificacao=ClassificacaoCena.RESTRITA.value,
        origem_restricao="DEMANDA_SINTETICA_01",
        cog_bucket="cog-restrita",
        cog_key="sar/2026/11/sintetico_br_fn_r01.cog.tif",
        polarizacoes_disponiveis=["HH", "HV", "VV", "VH"],
        tamanho_estimado_mb=Decimal("328.45"),
        referencia_bruta_zona3="zona3://bruto/restrito/segredo_fn_r01.safe",
    )
    cena_restrita.sistema_espacial = sis_sar

    sol_a = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000001"),
        email="sol.a@sintetico.cope.gov.br",
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
        cenas_restritas_autorizadas_ids=[cena_restrita.id],
    )
    sol_b_sil = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000002"),
        email="sol.b@sintetico.cope.gov.br",
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
    )
    sol_desc = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000003"),
        email="sol.desc@sintetico.cope.gov.br",
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
    )
    admin = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000004"),
        email="admin@sintetico.cope.gov.br",
        perfil=PerfilUsuario.ADMIN.value,
        status_conta=StatusConta.ATIVA.value,
        cenas_restritas_autorizadas_ids=[cena_restrita.id],  # mesmo listado, ADMIN é sempre bloqueado
    )

    db_fake = _FakeDbEntregas(
        cenas=[cena_aberta, cena_restrita],
        usuarios=[sol_a, sol_b_sil, sol_desc, admin],
    )
    usuario_atual = {"u": admin}

    async def _override_db():
        yield db_fake

    async def _override_user():
        return usuario_atual["u"]

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_active_user] = _override_user
    app.dependency_overrides[get_settings] = lambda: cfg

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # (a1) ADMIN bloqueado (403) em cena RESTRITA (estimativa e criação) + AlertaSeguranca
            r_adm_est = await client.post(
                "/api/v1/entregas/estimar",
                json={"cena_stac_id": str(cena_restrita.id)},
            )
            assert r_adm_est.status_code == 403
            assert r_adm_est.json()["codigo_erro"] == "VIOLACAO_SEGREGACAO_ADMIN"
            assert any(
                a.categoria_etir == "VIOLACAO_SEGREGACAO_FUNCOES_ADMIN" for a in db_fake.alertas
            )

            # (a2) SOLICITANTE sem liberação: 404 em SILENCIOSO, 403 em DESCOBERTA_LIBERACAO
            usuario_atual["u"] = sol_b_sil
            r_sil = await client.post(
                "/api/v1/entregas",
                json={"cena_stac_id": str(cena_restrita.id)},
            )
            assert r_sil.status_code == 404

            usuario_atual["u"] = sol_desc
            r_desc = await client.post(
                "/api/v1/entregas",
                json={"cena_stac_id": str(cena_restrita.id)},
            )
            assert r_desc.status_code == 403
            assert r_desc.json()["codigo_erro"] == "LIBERACAO_ACESSO_OBRIGATORIA"

            # (b1) SOLICITANTE autorizado cria entrega TECNICO_COMPLETO_SLC (Zona 3 -> staging)
            usuario_atual["u"] = sol_a
            r_slc = await client.post(
                "/api/v1/entregas",
                json={
                    "cena_stac_id": str(cena_restrita.id),
                    "perfil_entrega": "TECNICO_COMPLETO_SLC",
                    "modo_entrega": "DOWNLOAD_COMPLETO",
                    "polarizacoes_selecionadas": ["VV", "VH"],
                },
            )
            assert r_slc.status_code == 201
            body_slc = r_slc.json()
            assert body_slc["status"] == "PRONTO"
            assert "referencia_bruta_zona3" not in body_slc
            assert "segredo_fn_r01.safe" not in str(body_slc)
            job_restrito_id = body_slc["id"]
            sha_esperado = body_slc["sha256_pacote"]
            assert len(sha_esperado) == 64

            # (a3) ADMIN tentando baixar o job_id RESTRITO de sol_a -> 403 VIOLACAO_SEGREGACAO_ADMIN
            usuario_atual["u"] = admin
            r_adm_dl = await client.get(f"/api/v1/entregas/{job_restrito_id}/download")
            assert r_adm_dl.status_code == 403
            assert r_adm_dl.json()["codigo_erro"] == "VIOLACAO_SEGREGACAO_ADMIN"

            # (a4) Solicitante B tentando baixar o job_id de Solicitante A -> 403 isolamento
            usuario_atual["u"] = sol_b_sil
            r_b_dl = await client.get(f"/api/v1/entregas/{job_restrito_id}/download")
            assert r_b_dl.status_code == 403
            assert any(
                l.motivo_codigo == "ISOLAMENTO_SOLICITANTE_VIOLADO"
                and l.decisao == DecisaoAuditoria.NEGADO.value
                for l in db_fake.logs
            )

            # (b2) Download completo (200), SHA-256 exato e Cache-Control no-store para cena RESTRITA
            usuario_atual["u"] = sol_a
            r_dl_full = await client.get(f"/api/v1/entregas/{job_restrito_id}/download")
            assert r_dl_full.status_code == 200
            assert r_dl_full.headers["accept-ranges"] == "bytes"
            assert r_dl_full.headers["x-content-sha256"] == sha_esperado
            assert "no-store" in r_dl_full.headers["cache-control"]
            assert hashlib.sha256(r_dl_full.content).hexdigest() == sha_esperado
            assert body_slc["marca_dagua_rastreio_id"].encode("utf-8") in r_dl_full.content

            # (b3) Download retomável Range: bytes=... -> 206 Partial Content e 416 inválido
            total_bytes = len(r_dl_full.content)
            r_part1 = await client.get(
                f"/api/v1/entregas/{job_restrito_id}/download",
                headers={"Range": "bytes=0-31"},
            )
            r_part2 = await client.get(
                f"/api/v1/entregas/{job_restrito_id}/download",
                headers={"Range": "bytes=32-63"},
            )
            assert r_part1.status_code == 206
            assert r_part2.status_code == 206
            assert r_part1.headers["content-range"] == f"bytes 0-31/{total_bytes}"
            assert r_part2.headers["content-range"] == f"bytes 32-63/{total_bytes}"
            assert r_part1.content + r_part2.content == r_dl_full.content[:64]

            r_range_inv = await client.get(
                f"/api/v1/entregas/{job_restrito_id}/download",
                headers={"Range": f"bytes={total_bytes + 10}-{total_bytes + 20}"},
            )
            assert r_range_inv.status_code == 416
            assert r_range_inv.headers["content-range"] == f"bytes */{total_bytes}"

            # (b4) Bloqueio 410 GONE após expiração de TTL em staging-deliveries
            job_obj = next(j for j in db_fake.jobs if str(j.id) == job_restrito_id)
            passado = datetime.now(timezone.utc) - timedelta(seconds=10)
            job_obj.expira_em_utc = passado
            storage = get_storage_service(cfg)
            assert isinstance(storage, MockS3StorageBackend)
            storage.definir_metadata_mock(
                BucketRole.STAGING,
                job_obj.staging_key,
                {"expira_em_utc": passado.isoformat()},
            )
            r_exp = await client.get(f"/api/v1/entregas/{job_restrito_id}/download")
            assert r_exp.status_code == 410
            assert r_exp.json()["codigo_erro"] == "ENTREGA_STAGING_EXPIRADA"
            assert job_obj.status == StatusJobEntrega.EXPIRADO.value
    finally:
        app.dependency_overrides.clear()


async def test_deteccao_automatica_pico_download_recorte() -> None:
    reset_mock_storage()
    cfg = _settings_teste(EXTRACTION_SPIKE_WINDOW_MINUTES=10, EXTRACTION_SPIKE_MAX_JOBS=3)

    sis_opt = _SistemaFake(
        id=UUID("aaaaaaaa-0000-4000-8000-000000000001"),
        codigo="COPE-OPT-BR1",
        tipo_sensor="OPTICO",
    )
    cena_aberta = CenaFake(
        id=UUID("11111111-1111-4111-8111-111111111111"),
        stac_id="SINTETICO-BR-DF-001",
        sistema_espacial_id=sis_opt.id,
        bbox=[-48.08, -15.92, -47.72, -15.63],
        classificacao=ClassificacaoCena.ABERTA.value,
        origem_restricao=None,
        cog_bucket="cog-aberta",
        cog_key="optico/2026/11/sintetico_br_df_001.cog.tif",
        polarizacoes_disponiveis=["R", "G", "B", "NIR"],
        tamanho_estimado_mb=Decimal("142.30"),
    )
    cena_aberta.sistema_espacial = sis_opt

    sol = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000010"),
        email="sol.pico@sintetico.cope.gov.br",
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
    )
    db_fake = _FakeDbEntregas(cenas=[cena_aberta], usuarios=[sol])

    async def _override_db():
        yield db_fake

    async def _override_user():
        return sol

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_active_user] = _override_user
    app.dependency_overrides[get_settings] = lambda: cfg

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 3 criações consecutivas na janela <= 10 min atingem o limiar configurado (3)
            for _ in range(3):
                r = await client.post(
                    "/api/v1/entregas",
                    json={
                        "cena_stac_id": str(cena_aberta.id),
                        "perfil_entrega": "OPERACIONAL_COG_16BIT",
                        "modo_entrega": "DOWNLOAD_COMPLETO",
                    },
                )
                assert r.status_code == 201

            alertas_pico = [
                a for a in db_fake.alertas if a.categoria_etir == "PICO_DOWNLOAD_RECORTE"
            ]
            assert len(alertas_pico) >= 1
            assert alertas_pico[0].usuario_id == sol.id
            assert len(alertas_pico[0].logs_relacionados_ids) >= 3
    finally:
        app.dependency_overrides.clear()
