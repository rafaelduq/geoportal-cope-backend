"""Testes da Etapa B4: Console ADMIN, Higiene, Sistemas Dinâmicos, Reclassificação e ETIR."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy.dialects import postgresql

from app.api.deps import get_current_active_user
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.main import app
from app.models.auditoria import AlertaSeguranca, DecisaoAuditoria, LogAuditoria, StatusAlerta
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.job_entrega import JobEntrega
from app.models.pedido_imageamento import PedidoImageamento
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta, Usuario
from app.services.storage_service import BucketRole, MockS3StorageBackend, get_storage_service, reset_mock_storage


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


class _FakeDbAdmin:
    def __init__(
        self,
        *,
        usuarios: list[Usuario],
        sistemas: list[SistemaEspacial],
        cenas: list[CenaStac],
        pedidos: list[Any] | None = None,
        jobs: list[JobEntrega] | None = None,
    ) -> None:
        self.usuarios = list(usuarios)
        self.sistemas = list(sistemas)
        self.cenas = list(cenas)
        self.pedidos = list(pedidos or [])
        self.jobs = list(jobs or [])
        self.logs: list[LogAuditoria] = []
        self.alertas: list[AlertaSeguranca] = []
        self.sqls_compilados: list[str] = []
        self.commits = 0

    def add(self, obj: Any) -> None:
        if isinstance(obj, Usuario) and obj not in self.usuarios:
            self.usuarios.append(obj)
        elif isinstance(obj, SistemaEspacial) and obj not in self.sistemas:
            self.sistemas.append(obj)
        elif isinstance(obj, LogAuditoria):
            self.logs.append(obj)
        elif isinstance(obj, AlertaSeguranca):
            self.alertas.append(obj)

    async def delete(self, obj: Any) -> None:
        if isinstance(obj, Usuario) and obj in self.usuarios:
            self.usuarios.remove(obj)
        elif isinstance(obj, SistemaEspacial) and obj in self.sistemas:
            self.sistemas.remove(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def execute(self, stmt: Any) -> _FakeResult:
        if isinstance(stmt, str) or "PostGIS_Version" in str(stmt):
            return _FakeResult([], scalar_val="3.4.2-mock")

        sql_txt = str(stmt)
        compilado = stmt.compile(dialect=postgresql.dialect())
        self.sqls_compilados.append(str(compilado))
        params = dict(compilado.params)

        if "FROM usuarios" in sql_txt:
            if "count(" in sql_txt.lower():
                filtrados = list(self.usuarios)
                for k, v in params.items():
                    if "perfil" in k and isinstance(v, str):
                        filtrados = [u for u in filtrados if u.perfil == v]
                    elif "status_conta" in k and isinstance(v, str):
                        filtrados = [u for u in filtrados if u.status_conta == v]
                return _FakeResult([], scalar_val=len(filtrados))
            for k, v in params.items():
                if k.startswith("id_") and isinstance(v, UUID):
                    return _FakeResult([u for u in self.usuarios if u.id == v])
                if k.startswith("email_") and isinstance(v, str):
                    return _FakeResult([u for u in self.usuarios if u.email == v])
            return _FakeResult(list(self.usuarios))

        if "FROM sistemas_espaciais" in sql_txt:
            for k, v in params.items():
                if k.startswith("id_") and isinstance(v, UUID):
                    return _FakeResult([s for s in self.sistemas if s.id == v])
                if k.startswith("codigo_") and isinstance(v, str):
                    return _FakeResult([s for s in self.sistemas if s.codigo == v])
            return _FakeResult(list(self.sistemas))

        if "FROM cenas_stac" in sql_txt:
            if "count(" in sql_txt.lower():
                filtrados = list(self.cenas)
                for k, v in params.items():
                    if "sistema_espacial_id" in k and isinstance(v, UUID):
                        filtrados = [c for c in filtrados if c.sistema_espacial_id == v]
                return _FakeResult([], scalar_val=len(filtrados))
            for k, v in params.items():
                if k.startswith("id_") and isinstance(v, UUID):
                    return _FakeResult([c for c in self.cenas if c.id == v])
            return _FakeResult(list(self.cenas))

        if "FROM pedidos_imageamento" in sql_txt:
            if "count(" in sql_txt.lower():
                filtrados = list(self.pedidos)
                for k, v in params.items():
                    if "sistema_espacial_id" in k and isinstance(v, UUID):
                        filtrados = [p for p in filtrados if p.sistema_espacial_id == v]
                    elif "solicitante_id" in k and isinstance(v, UUID):
                        filtrados = [p for p in filtrados if p.solicitante_id == v]
                return _FakeResult([], scalar_val=len(filtrados))
            return _FakeResult(list(self.pedidos))

        if "FROM jobs_entrega" in sql_txt:
            if "count(" in sql_txt.lower():
                filtrados = list(self.jobs)
                for k, v in params.items():
                    if "solicitante_id" in k and isinstance(v, UUID):
                        filtrados = [j for j in filtrados if j.solicitante_id == v]
                return _FakeResult([], scalar_val=len(filtrados))
            return _FakeResult(list(self.jobs))

        if "FROM logs_auditoria" in sql_txt:
            filtrados = list(self.logs)
            if " IN " in sql_txt:
                ids_alvo = set()
                for v in params.values():
                    if isinstance(v, (list, tuple, set)):
                        ids_alvo.update(v)
                    elif isinstance(v, UUID):
                        ids_alvo.add(v)
                filtrados = [l for l in filtrados if l.id in ids_alvo]
            else:
                for k, v in params.items():
                    if "acao" in k and isinstance(v, str):
                        filtrados = [l for l in filtrados if l.acao == v]
                    elif "decisao" in k and isinstance(v, str):
                        filtrados = [l for l in filtrados if l.decisao == v]
                    elif "recurso_tipo" in k and isinstance(v, str):
                        filtrados = [l for l in filtrados if l.recurso_tipo == v]
            if "count(" in sql_txt.lower():
                return _FakeResult([], scalar_val=len(filtrados))
            filtrados.sort(key=lambda l: l.ocorrido_em, reverse=True)
            return _FakeResult(filtrados)

        if "FROM alertas_seguranca" in sql_txt:
            filtrados = list(self.alertas)
            for k, v in params.items():
                if k.startswith("id_") and isinstance(v, UUID):
                    return _FakeResult([a for a in filtrados if a.id == v])
                elif "categoria_etir" in k and isinstance(v, str):
                    filtrados = [a for a in filtrados if a.categoria_etir == v]
                elif "status" in k and isinstance(v, str):
                    filtrados = [a for a in filtrados if a.status == v]
            if "count(" in sql_txt.lower():
                return _FakeResult([], scalar_val=len(filtrados))
            filtrados.sort(key=lambda a: a.criado_em, reverse=True)
            return _FakeResult(filtrados)

        return _FakeResult([])


def _settings_admin() -> Settings:
    return Settings(
        APP_ENV="test",
        S3_STORAGE_MODE="mock",
        TITILER_MODE="mock",
        OPERATIONAL_CONNECTOR_MODE="mock",
        ACCOUNT_INACTIVITY_DAYS_THRESHOLD=90,
        ADMIN_ACTIVE_ALERT_THRESHOLD=2,
        JWT_SECRET_KEY="segredo-super-confidencial-nao-expor",
    )


def _criar_usuario(
    email: str,
    perfil: PerfilUsuario,
    *,
    status_conta: StatusConta = StatusConta.ATIVA,
    ultimo_acesso_em: datetime | None = None,
) -> Usuario:
    agora = datetime.now(timezone.utc)
    return Usuario(
        id=uuid4(),
        email=email,
        nome=email.split("@")[0].replace(".", " ").title(),
        organizacao="COPE-GOV (Sintético)",
        perfil=perfil.value,
        status_conta=status_conta.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
        cenas_restritas_autorizadas_ids=[],
        oidc_subject=None,
        ultimo_acesso_em=ultimo_acesso_em,
        criado_em=agora - timedelta(days=120),
        atualizado_em=agora,
    )


async def test_guarda_admin_higiene_ultimo_admin_e_sistemas_dinamicos() -> None:
    cfg = _settings_admin()
    agora = datetime.now(timezone.utc)

    admin1 = _criar_usuario("admin1@sintetico.cope.gov.br", PerfilUsuario.ADMIN, ultimo_acesso_em=agora)
    admin2 = _criar_usuario("admin2@sintetico.cope.gov.br", PerfilUsuario.ADMIN, ultimo_acesso_em=agora)
    admin3 = _criar_usuario("admin3@sintetico.cope.gov.br", PerfilUsuario.ADMIN, ultimo_acesso_em=agora)
    sol_antigo = _criar_usuario(
        "antigo@sintetico.cope.gov.br",
        PerfilUsuario.SOLICITANTE,
        status_conta=StatusConta.ATIVA,
        ultimo_acesso_em=agora - timedelta(days=110),
    )
    eng = _criar_usuario("eng@sintetico.cope.gov.br", PerfilUsuario.ENGENHEIRO_COPE, ultimo_acesso_em=agora)
    inativo = _criar_usuario(
        "inat@sintetico.cope.gov.br",
        PerfilUsuario.ADMIN,
        status_conta=StatusConta.INATIVA,
        ultimo_acesso_em=agora - timedelta(days=150),
    )

    sis_vinculado = SistemaEspacial(
        id=uuid4(),
        codigo="COPE-OPT-BR1",
        nome="Óptico BR1",
        tipo_sensor="OPTICO",
        operador="COPE",
        polarizacoes_bandas_suportadas=["R", "G", "B"],
        resolucao_espacial_m=Decimal("2.00"),
        suporta_nova_coleta=True,
        conector_chave="mock",
        parametros_conector={},
        ativo=True,
        criado_em=agora,
        atualizado_em=agora,
    )
    cena_v = CenaStac(
        id=uuid4(),
        stac_id="SINTETICO-VINCULO-01",
        sistema_espacial_id=sis_vinculado.id,
        data_aquisicao=agora,
        geometria=None,
        bbox=[-48.0, -15.9, -47.7, -15.6],
        envelope_grade_05=None,
        bbox_grade_05=[-48.0, -16.0, -47.5, -15.5],
        classificacao=ClassificacaoCena.ABERTA.value,
        origem_restricao=None,
        cog_bucket="cog-aberta",
        cog_key="optico/2026/11/sintetico_br_df_001.cog.tif",
        thumbnail_key="thumbs/sintetico_br_df_001.png",
        file_checksum_sha256="a" * 64,
        polarizacoes_disponiveis=["R", "G", "B"],
        tamanho_estimado_mb=Decimal("100.00"),
        metadados_stac={},
        referencia_bruta_zona3="zona3://bruto/opt/01.tar",
        criado_em=agora,
        atualizado_em=agora,
    )

    db_fake = _FakeDbAdmin(
        usuarios=[admin1, admin2, admin3, sol_antigo, eng, inativo],
        sistemas=[sis_vinculado],
        cenas=[cena_v],
    )
    usuario_atual = {"u": sol_antigo}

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
            # (d1) Não-ADMIN e conta INATIVA bloqueados com 403 + Log NEGADO + Alerta ACESSO_FORA_ESCOPO
            for intruso in (sol_antigo, eng, inativo):
                usuario_atual["u"] = intruso
                r_forb = await client.get("/api/v1/admin/higiene-contas")
                assert r_forb.status_code == 403
            assert sum(1 for a in db_fake.alertas if a.categoria_etir == "ACESSO_FORA_ESCOPO") == 3

            # (d2) Higiene de contas sinaliza > 2 ADMINs ativos e conta ATIVA > 90 dias sem acesso
            usuario_atual["u"] = admin1
            r_hig = await client.get("/api/v1/admin/higiene-contas")
            assert r_hig.status_code == 200
            hig = r_hig.json()
            assert hig["admins_ativos_count"] == 3
            assert hig["alerta_excesso_admins_ativos"] is True
            assert hig["contas_ativas_sem_acesso_90d_count"] == 1
            assert hig["contas_ativas_inativas_90d"][0]["email"] == "antigo@sintetico.cope.gov.br"

            # Filtro de higiene na listagem de usuários
            r_list_in = await client.get("/api/v1/admin/usuarios?inativos_higiene=true")
            assert r_list_in.status_code == 200
            emails_in = {u["email"] for u in r_list_in.json()["itens"]}
            assert {"antigo@sintetico.cope.gov.br", "inat@sintetico.cope.gov.br"}.issubset(emails_in)

            # (d3) Proteção do último ADMIN ativo contra bloqueio/rebaixamento
            r_bloq2 = await client.post(
                f"/api/v1/admin/usuarios/{admin2.id}/status",
                json={"novo_status": "BLOQUEADA", "motivo": "Redução planejada de privilégios administrativos."},
            )
            assert r_bloq2.status_code == 200
            r_bloq3 = await client.post(
                f"/api/v1/admin/usuarios/{admin3.id}/status",
                json={"novo_status": "INATIVA", "motivo": "Redução planejada de privilégios administrativos."},
            )
            assert r_bloq3.status_code == 200

            # Agora admin1 é o último ADMIN ativo -> bloqueio, rebaixamento e auto-exclusão devem dar 409
            r_ult_st = await client.post(
                f"/api/v1/admin/usuarios/{admin1.id}/status",
                json={"novo_status": "BLOQUEADA", "motivo": "Tentativa indevida de bloquear último ADMIN."},
            )
            assert r_ult_st.status_code == 409
            r_ult_perf = await client.patch(
                f"/api/v1/admin/usuarios/{admin1.id}",
                json={"perfil": "SOLICITANTE"},
            )
            assert r_ult_perf.status_code == 409
            r_ult_del = await client.delete(f"/api/v1/admin/usuarios/{admin1.id}")
            assert r_ult_del.status_code == 409

            # (d4) CRUD dinâmico de sistemas espaciais e proteção contra exclusão com vínculos
            r_novo_sis = await client.post(
                "/api/v1/admin/sistemas",
                json={
                    "codigo": "HIPER-BR-2027",
                    "nome": "Missão Hiperespectral Sintética",
                    "tipo_sensor": "HIPERESPECTRAL",
                    "operador": "COPE-DEV",
                    "polarizacoes_bandas_suportadas": ["VNIR", "SWIR"],
                    "resolucao_espacial_m": "5.50",
                    "suporta_nova_coleta": True,
                },
            )
            assert r_novo_sis.status_code == 201
            novo_sis_id = r_novo_sis.json()["id"]

            r_del_sem_vinc = await client.delete(f"/api/v1/admin/sistemas/{novo_sis_id}")
            assert r_del_sem_vinc.status_code == 200
            assert r_del_sem_vinc.json()["acao_executada"] == "REMOVIDO_FISICAMENTE"

            # Sistema vinculado: 409 sem flag, inativação segura com flag
            r_del_vinc = await client.delete(f"/api/v1/admin/sistemas/{sis_vinculado.id}")
            assert r_del_vinc.status_code == 409
            r_inat_vinc = await client.delete(
                f"/api/v1/admin/sistemas/{sis_vinculado.id}?inativar_se_vinculado=true"
            )
            assert r_inat_vinc.status_code == 200
            assert r_inat_vinc.json()["acao_executada"] == "INATIVADO_POR_VINCULO"
            assert sis_vinculado.ativo is False
    finally:
        app.dependency_overrides.clear()


async def test_reclassificacao_segura_movimentacao_buckets_etir_e_health() -> None:
    reset_mock_storage()
    cfg = _settings_admin()
    storage = get_storage_service(cfg)
    assert isinstance(storage, MockS3StorageBackend)

    agora = datetime.now(timezone.utc)
    admin = _criar_usuario("admin@sintetico.cope.gov.br", PerfilUsuario.ADMIN, ultimo_acesso_em=agora)
    cena = CenaStac(
        id=uuid4(),
        stac_id="SINTETICO-BR-DF-001",
        sistema_espacial_id=uuid4(),
        data_aquisicao=agora,
        geometria=None,
        bbox=[-48.08, -15.92, -47.72, -15.63],
        envelope_grade_05=None,
        bbox_grade_05=[-48.5, -16.0, -47.5, -15.5],
        classificacao=ClassificacaoCena.ABERTA.value,
        origem_restricao=None,
        cog_bucket="cog-aberta",
        cog_key="optico/2026/11/sintetico_br_df_001.cog.tif",
        thumbnail_key="thumbs/sintetico_br_df_001.png",
        file_checksum_sha256="b" * 64,
        polarizacoes_disponiveis=["R", "G", "B", "NIR"],
        tamanho_estimado_mb=Decimal("142.30"),
        metadados_stac={},
        referencia_bruta_zona3="zona3://bruto/opt/df_001.tar",
        criado_em=agora,
        atualizado_em=agora,
    )

    assert storage.existe_objeto(BucketRole.COG_ABERTA, cena.cog_key)
    assert not storage.existe_objeto(BucketRole.COG_RESTRITA, cena.cog_key)

    db_fake = _FakeDbAdmin(usuarios=[admin], sistemas=[], cenas=[cena])

    async def _override_db():
        yield db_fake

    async def _override_user():
        return admin

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_active_user] = _override_user
    app.dependency_overrides[get_settings] = lambda: cfg

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # (e1) Reclassificação sem motivo >= 10 chars ou sem origem_restricao -> 400
            r_curto = await client.post(
                f"/api/v1/admin/cenas/{cena.id}/reclassificar",
                json={"nova_classificacao": "RESTRITA", "origem_restricao": "DOC-01", "motivo": "curto"},
            )
            assert r_curto.status_code == 400
            r_sem_orig = await client.post(
                f"/api/v1/admin/cenas/{cena.id}/reclassificar",
                json={"nova_classificacao": "RESTRITA", "motivo": "Motivo administrativo válido para restrição."},
            )
            assert r_sem_orig.status_code == 400

            # (e2) ABERTA -> RESTRITA move objeto fisicamente entre buckets e gera TROCA_CLASSIFICACAO
            r_recl = await client.post(
                f"/api/v1/admin/cenas/{cena.id}/reclassificar",
                json={
                    "nova_classificacao": "RESTRITA",
                    "origem_restricao": "DIRETRIZ_OPERACIONAL_SINTETICA_2026",
                    "motivo": "Reclassificação preventiva por interesse operacional da região.",
                },
            )
            assert r_recl.status_code == 200
            body = r_recl.json()
            assert body["bucket_anterior"] == "cog-aberta"
            assert body["bucket_novo"] == "cog-restrita"
            assert "bbox" not in body
            assert "cog_key" not in body
            assert not storage.existe_objeto(BucketRole.COG_ABERTA, cena.cog_key)
            assert storage.existe_objeto(BucketRole.COG_RESTRITA, cena.cog_key)
            assert not storage.existe_objeto(BucketRole.COG_ABERTA, cena.thumbnail_key)
            assert storage.existe_objeto(BucketRole.COG_RESTRITA, cena.thumbnail_key)

            alertas_troca = [a for a in db_fake.alertas if a.categoria_etir == "TROCA_CLASSIFICACAO"]
            assert len(alertas_troca) == 1
            alerta_id = alertas_troca[0].id

            # Segregação imediata: ADMIN é bloqueado no tile e não vê a cena RESTRITA no catálogo
            r_tile_adm = await client.get(f"/api/v1/tiles/{cena.id}/quicklook.png")
            assert r_tile_adm.status_code == 403
            assert r_tile_adm.json()["codigo_erro"] == "VIOLACAO_SEGREGACAO_ADMIN"

            # Console ADMIN lista cenas de forma sanitizada (sem bbox, geometria, cog_key ou checksum)
            r_admin_cenas = await client.get("/api/v1/admin/cenas?classificacao=RESTRITA")
            assert r_admin_cenas.status_code == 200
            assert r_admin_cenas.json()["total"] == 1
            item_admin = r_admin_cenas.json()["itens"][0]
            assert item_admin["id"] == str(cena.id)
            assert item_admin["classificacao"] == "RESTRITA"
            for campo_proibido in (
                "bbox",
                "bbox_regional_05",
                "geometria",
                "cog_key",
                "thumbnail_key",
                "links_conteudo",
                "file_checksum_sha256",
                "referencia_bruta_zona3",
            ):
                assert campo_proibido not in item_admin

            # (f1) Exportação de logs em JSON e CSV (com proteção anti-CSV-injection)
            db_fake.logs[0].motivo_codigo = "=CMD|'/C calc'!A0"
            r_logs_csv = await client.get("/api/v1/admin/logs/exportar?formato=csv")
            assert r_logs_csv.status_code == 200
            assert "text/csv" in r_logs_csv.headers["content-type"]
            assert "'=CMD" in r_logs_csv.text

            r_logs_json = await client.get("/api/v1/admin/logs/exportar?formato=json")
            assert r_logs_json.status_code == 200
            assert isinstance(r_logs_json.json(), list)

            # (f2) Exportação PacoteIncidenteETIR com recálculo independente do manifesto SHA-256
            r_etir = await client.get(f"/api/v1/admin/alertas/{alerta_id}/pacote-etir")
            assert r_etir.status_code == 200
            pacote = r_etir.json()
            assert r_etir.headers["x-content-sha256"] == pacote["manifesto_integridade_sha256"]
            assert pacote["alerta"]["status"] == StatusAlerta.EXPORTADO_ETIR.value

            logs_ord = sorted(
                pacote["linha_do_tempo_logs"],
                key=lambda item: (item["ocorrido_em"], item["id"]),
            )
            payload_canonico = {
                "versao_esquema": "1.0",
                "alerta": pacote["alerta"],
                "linha_do_tempo_logs": logs_ord,
                "resumo_tecnico_ptbr": pacote["resumo_tecnico_ptbr"],
            }
            sha_recalculado = hashlib.sha256(
                json.dumps(payload_canonico, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
            assert sha_recalculado == pacote["manifesto_integridade_sha256"]
            assert any(
                l.acao == "ADMIN_EXPORTAR_PACOTE_ETIR"
                and l.decisao == DecisaoAuditoria.PERMITIDO.value
                for l in db_fake.logs
            )

            # (e3) Reversão RESTRITA -> ABERTA limpa origem_restricao e devolve objeto ao cog-aberta
            r_rev = await client.post(
                f"/api/v1/admin/cenas/{cena.id}/reclassificar",
                json={
                    "nova_classificacao": "ABERTA",
                    "motivo": "Encerramento formal da restrição após revisão documental.",
                },
            )
            assert r_rev.status_code == 200
            assert cena.origem_restricao is None
            assert storage.existe_objeto(BucketRole.COG_ABERTA, cena.cog_key)
            assert not storage.existe_objeto(BucketRole.COG_RESTRITA, cena.cog_key)

            # (f3) Observabilidade /health-detalhado sem segredos nem URIs internas
            r_hd = await client.get("/api/v1/admin/health-detalhado")
            assert r_hd.status_code == 200
            hd = r_hd.json()
            assert hd["modos_operacao"]["storage_mode"] == "mock"
            assert hd["modos_operacao"]["operational_connector_mode"] == "mock"
            assert hd["modos_operacao"]["delivery_executor_mode"] == "inline"
            texto_hd = json.dumps(hd)
            assert "segredo-super-confidencial-nao-expor" not in texto_hd
            assert "postgresql+asyncpg://" not in texto_hd
            assert "http://tiler:8000" not in texto_hd

            # Regressão PostgreSQL: FOR UPDATE precisa restringir a tabela cenas_stac (outer join lazy="joined")
            sqls_lock = [s for s in db_fake.sqls_compilados if "FOR UPDATE" in s and "FROM cenas_stac" in s]
            assert sqls_lock, "Esperava consulta SELECT ... FOR UPDATE sobre cenas_stac na reclassificação."
            for sql_lock in sqls_lock:
                assert sql_lock.rstrip().endswith("FOR UPDATE OF cenas_stac"), sql_lock
    finally:
        app.dependency_overrides.clear()
