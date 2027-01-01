"""Testes da Fila do Engenheiro COPE, máquina STAPI, concorrência, liberação atômica e ETIR."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
from shapely.geometry import box
from sqlalchemy.dialects import postgresql

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.main import app
from app.models.auditoria import AlertaSeguranca, DecisaoAuditoria, LogAuditoria
from app.models.cena_stac import ClassificacaoCena
from app.models.pedido_imageamento import (
    ModalidadePedido,
    PedidoImageamento,
    PrioridadePedido,
    StatusPedido,
    mapear_status_para_stapi,
)
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta, Usuario
from app.services.audit_service import montar_pacote_incidente_etir
from app.services.fila_cope_service import (
    construir_query_demandas_concorrentes,
    construir_query_fila_cope,
)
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


class _FakeDbFila:
    def __init__(
        self,
        *,
        sistemas: list[Any],
        cenas: list[Any],
        usuarios: list[Any],
        pedidos: list[PedidoImageamento],
    ) -> None:
        self.sistemas = list(sistemas)
        self.cenas = list(cenas)
        self.usuarios = list(usuarios)
        self.pedidos = list(pedidos)
        self.logs: list[LogAuditoria] = []
        self.alertas: list[AlertaSeguranca] = []
        self.commits = 0

    def add(self, obj: Any) -> None:
        if isinstance(obj, LogAuditoria):
            self.logs.append(obj)
        elif isinstance(obj, AlertaSeguranca):
            self.alertas.append(obj)
        elif isinstance(obj, PedidoImageamento):
            self.pedidos.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def execute(self, stmt: Any) -> _FakeResult:
        sql_txt = str(stmt)
        params = dict(stmt.compile(dialect=postgresql.dialect()).params)

        if "count(" in sql_txt.lower():
            return _FakeResult([], scalar_val=len(self.pedidos))
        if "FROM cenas_stac" in sql_txt:
            for v in params.values():
                if isinstance(v, UUID):
                    return _FakeResult([c for c in self.cenas if c.id == v])
            return _FakeResult(self.cenas)
        if "FROM sistemas_espaciais" in sql_txt:
            for v in params.values():
                if isinstance(v, UUID):
                    return _FakeResult([s for s in self.sistemas if s.id == v])
            return _FakeResult(self.sistemas)
        if "FROM usuarios" in sql_txt:
            for v in params.values():
                if isinstance(v, UUID):
                    return _FakeResult([u for u in self.usuarios if u.id == v])
            return _FakeResult(self.usuarios)
        if "AS pedido_base" in sql_txt and "AS pedido_concorrente" in sql_txt:
            pares = []
            abertos = {
                StatusPedido.SOLICITADO.value,
                StatusPedido.TRIAGEM.value,
                StatusPedido.AGUARDANDO_LIBERACAO.value,
                StatusPedido.APROVADO.value,
                StatusPedido.EM_COLETA.value,
            }
            for p1 in self.pedidos:
                if p1.status not in abertos or not p1.bbox_aoi:
                    continue
                for p2 in self.pedidos:
                    if p1.id == p2.id or p2.status not in abertos or not p2.bbox_aoi:
                        continue
                    if p1.sistema_espacial_id != p2.sistema_espacial_id:
                        continue
                    if not box(*p1.bbox_aoi).intersects(box(*p2.bbox_aoi)):
                        continue
                    if p1.janela_inicio and p2.janela_fim and p1.janela_inicio > p2.janela_fim:
                        continue
                    if p2.janela_inicio and p1.janela_fim and p2.janela_inicio > p1.janela_fim:
                        continue
                    pares.append((p1.id, p2))
            return _FakeResult(pares)
        if "FROM pedidos_imageamento" in sql_txt:
            for k, v in params.items():
                if k.startswith("id_") and isinstance(v, UUID):
                    return _FakeResult([p for p in self.pedidos if p.id == v])
            peso = {"CRITICA": 1, "ALTA": 2, "MEDIA": 3, "BAIXA": 4}
            ordenados = sorted(
                self.pedidos,
                key=lambda p: (peso.get(p.prioridade, 9), p.criado_em),
            )
            return _FakeResult(ordenados)
        return _FakeResult([])


def _criar_pedido_fake(
    *,
    protocolo: str,
    solicitante_id: UUID,
    sistema_espacial_id: UUID | None,
    modalidade: ModalidadePedido,
    status: StatusPedido,
    prioridade: PrioridadePedido = PrioridadePedido.MEDIA,
    cena_stac_id: UUID | None = None,
    bbox_aoi: list[float] | None = None,
    janela_inicio: datetime | None = None,
    janela_fim: datetime | None = None,
) -> PedidoImageamento:
    agora = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    return PedidoImageamento(
        id=uuid4(),
        protocolo=protocolo,
        solicitante_id=solicitante_id,
        engenheiro_responsavel_id=None,
        sistema_espacial_id=sistema_espacial_id,
        cena_stac_id=cena_stac_id,
        modalidade=modalidade.value,
        status=status.value,
        status_stapi=mapear_status_para_stapi(status),
        prioridade=prioridade.value,
        finalidade="Monitoramento sintético",
        orgao_demandante="Unidade Beta",
        geometria_aoi=None,
        bbox_aoi=bbox_aoi,
        janela_inicio=janela_inicio or agora,
        janela_fim=janela_fim or (agora + timedelta(days=4)),
        justificativa="Justificativa operacional sintética para teste.",
        motivo_rejeicao=None,
        parametros_solicitados={},
        possui_cobertura_acervo_oculta=False,
        ordem_externa_zona3_id=None,
        historico=[
            {
                "status_anterior": None,
                "status_novo": status.value,
                "status_stapi": mapear_status_para_stapi(status),
                "em_utc": agora.isoformat(),
                "ator_id": str(solicitante_id),
                "observacao": "Pedido aberto para validação.",
                "visivel_solicitante": True,
            }
        ],
        criado_em=agora,
        atualizado_em=agora,
    )


def test_compilacao_sql_postgis_fila_e_concorrencia() -> None:
    stmt_fila = construir_query_fila_cope(apenas_abertos=True, apenas_concorrentes=True)
    sql_fila = str(
        stmt_fila.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "ST_Intersects" in sql_fila
    assert "EXISTS" in sql_fila
    assert "CASE WHEN" in sql_fila

    stmt_conc = construir_query_demandas_concorrentes([uuid4()])
    sql_conc = str(
        stmt_conc.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "ST_Intersects(pedido_base.geometria_aoi, pedido_concorrente.geometria_aoi)" in sql_conc


async def test_guardas_etir_maquina_stapi_repriorizacao_rejeicao_e_concorrencia() -> None:
    sis_sar = _SistemaFake(
        id=UUID("aaaaaaaa-0000-4000-8000-000000000002"),
        codigo="COPE-SAR-X1",
        nome="Missão SAR Sintética X1",
        tipo_sensor="SAR",
    )
    solicitante = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000001"),
        email="solicitante@sintetico.cope.gov.br",
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
    )
    inativo = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000099"),
        email="inativo@sintetico.cope.gov.br",
        perfil=PerfilUsuario.ENGENHEIRO_COPE.value,
        status_conta=StatusConta.INATIVA.value,
    )
    admin = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000004"),
        email="admin@sintetico.cope.gov.br",
        perfil=PerfilUsuario.ADMIN.value,
        status_conta=StatusConta.ATIVA.value,
    )
    engenheiro = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000005"),
        email="engenheiro@sintetico.cope.gov.br",
        perfil=PerfilUsuario.ENGENHEIRO_COPE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
    )

    p1 = _criar_pedido_fake(
        protocolo="COPE-2026-CONC01",
        solicitante_id=solicitante.id,
        sistema_espacial_id=sis_sar.id,
        modalidade=ModalidadePedido.NOVA_COLETA,
        status=StatusPedido.SOLICITADO,
        prioridade=PrioridadePedido.MEDIA,
        bbox_aoi=[-48.10, -15.90, -47.70, -15.60],
    )
    p2 = _criar_pedido_fake(
        protocolo="COPE-2026-CONC02",
        solicitante_id=solicitante.id,
        sistema_espacial_id=sis_sar.id,
        modalidade=ModalidadePedido.NOVA_COLETA,
        status=StatusPedido.TRIAGEM,
        prioridade=PrioridadePedido.BAIXA,
        bbox_aoi=[-47.90, -15.80, -47.60, -15.50],
    )

    db_fake = _FakeDbFila(
        sistemas=[sis_sar],
        cenas=[],
        usuarios=[solicitante, inativo, admin, engenheiro],
        pedidos=[p1, p2],
    )
    usuario_atual = {"u": solicitante}

    async def _override_db():
        yield db_fake

    async def _override_user():
        return usuario_atual["u"]

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_active_user] = _override_user

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1) SOLICITANTE tentando acessar /api/v1/fila-cope -> 403 + Log NEGADO + AlertaSeguranca(ACESSO_FORA_ESCOPO)
            r_forb = await client.get("/api/v1/fila-cope")
            assert r_forb.status_code == 403
            assert any(
                a.categoria_etir == "ACESSO_FORA_ESCOPO" and a.usuario_id == solicitante.id
                for a in db_fake.alertas
            )
            alerta = db_fake.alertas[-1]
            logs_rel = [l for l in db_fake.logs if l.id in alerta.logs_relacionados_ids]
            assert len(logs_rel) == 1
            assert logs_rel[0].decisao == DecisaoAuditoria.NEGADO.value
            pacote = montar_pacote_incidente_etir(alerta=alerta, logs=logs_rel)
            assert len(pacote.manifesto_integridade_sha256) == 64

            # Conta INATIVA tentando fila COPE -> 403 + AlertaSeguranca
            usuario_atual["u"] = inativo
            r_inat = await client.get("/api/v1/fila-cope")
            assert r_inat.status_code == 403

            # ADMIN pode ler fila mas é bloqueado em mutações operacionais
            usuario_atual["u"] = admin
            r_admin_get = await client.get("/api/v1/fila-cope")
            assert r_admin_get.status_code == 200
            r_admin_mut = await client.post(
                f"/api/v1/fila-cope/{p1.id}/repriorizar",
                json={"prioridade": "CRITICA", "justificativa": "Tentativa administrativa indevida."},
            )
            assert r_admin_mut.status_code == 403

            # 2) ENGENHEIRO_COPE lista fila e vê demandas concorrentes
            usuario_atual["u"] = engenheiro
            r_fila = await client.get("/api/v1/fila-cope")
            assert r_fila.status_code == 200
            itens = r_fila.json()["itens"]
            assert len(itens) == 2
            item_p1 = next(i for i in itens if i["id"] == str(p1.id))
            assert item_p1["possui_demanda_concorrente"] is True
            assert item_p1["pedidos_concorrentes"][0]["protocolo"] == "COPE-2026-CONC02"

            # 3) Repriorização sem justificativa falha (400); com justificativa atualiza e grava histórico
            r_reprio_sem = await client.post(
                f"/api/v1/fila-cope/{p1.id}/repriorizar",
                json={"prioridade": "CRITICA", "justificativa": "curta"},
            )
            assert r_reprio_sem.status_code == 400

            r_reprio_ok = await client.post(
                f"/api/v1/fila-cope/{p1.id}/repriorizar",
                json={
                    "prioridade": "CRITICA",
                    "justificativa": "Demanda emergencial de defesa civil na região.",
                },
            )
            assert r_reprio_ok.status_code == 200
            assert r_reprio_ok.json()["prioridade"] == "CRITICA"
            assert len(r_reprio_ok.json()["historico"]) == 2

            # 4) Transição inválida na máquina de estados STAPI -> 409 + Log NEGADO
            r_inv = await client.post(
                f"/api/v1/fila-cope/{p1.id}/avancar-status",
                json={"novo_status": "EM_COLETA", "observacao": "Pulo indevido"},
            )
            assert r_inv.status_code == 409
            assert r_inv.json()["codigo_erro"] == "TRANSICAO_ESTADO_INVALIDA"
            assert db_fake.logs[-1].decisao == DecisaoAuditoria.NEGADO.value

            # 5) Fluxo válido: SOLICITADO -> TRIAGEM -> APROVADO -> EM_COLETA (acionando conector Zona 3)
            r_tri = await client.post(
                f"/api/v1/fila-cope/{p1.id}/avancar-status",
                json={"novo_status": "TRIAGEM", "observacao": "Em análise técnica."},
            )
            assert r_tri.status_code == 200
            assert r_tri.json()["status_stapi"] == "pending"

            r_apr = await client.post(
                f"/api/v1/fila-cope/{p1.id}/avancar-status",
                json={"novo_status": "APROVADO", "observacao": "Coleta aprovada."},
            )
            assert r_apr.status_code == 200
            assert r_apr.json()["status_stapi"] == "accepted"

            r_col = await client.post(
                f"/api/v1/fila-cope/{p1.id}/avancar-status",
                json={"novo_status": "EM_COLETA", "observacao": "Submetido ao satélite."},
            )
            assert r_col.status_code == 200
            assert r_col.json()["status"] == "EM_COLETA"
            assert r_col.json()["status_stapi"] == "processing"
            assert r_col.json()["ordem_externa_zona3_id"].startswith("Z3-MOCK-")

            # Consulta andamento na Zona 3
            r_z3 = await client.get(f"/api/v1/fila-cope/{p1.id}/ordem-zona3")
            assert r_z3.status_code == 200
            assert r_z3.json()["ordem_externa_id"] == r_col.json()["ordem_externa_zona3_id"]

            # 6) Rejeição sem motivo falha (400); com motivo conclui p2 como REJEITADO e bloqueia mutação futura
            r_rej_sem = await client.post(
                f"/api/v1/fila-cope/{p2.id}/rejeitar",
                json={"motivo": "nao"},
            )
            assert r_rej_sem.status_code == 400

            r_rej_ok = await client.post(
                f"/api/v1/fila-cope/{p2.id}/rejeitar",
                json={"motivo": "Pedido duplicado já contemplado pelo protocolo COPE-2026-CONC01."},
            )
            assert r_rej_ok.status_code == 200
            assert r_rej_ok.json()["status"] == "REJEITADO"
            assert r_rej_ok.json()["status_stapi"] == "rejected"
            assert "duplicado" in r_rej_ok.json()["motivo_rejeicao"]

            r_pos_terminal = await client.post(
                f"/api/v1/fila-cope/{p2.id}/repriorizar",
                json={"prioridade": "ALTA", "justificativa": "Tentativa após rejeição definitiva."},
            )
            assert r_pos_terminal.status_code == 409
    finally:
        app.dependency_overrides.clear()


async def test_aprovacao_liberacao_acesso_desbloqueia_cena_imediatamente(monkeypatch) -> None:
    sis_sar = _SistemaFake(
        id=UUID("aaaaaaaa-0000-4000-8000-000000000002"),
        codigo="COPE-SAR-X1",
        nome="Missão SAR Sintética X1",
        tipo_sensor="SAR",
    )
    cena_restrita = CenaFake(
        id=UUID("22222222-2222-4222-8222-222222222222"),
        stac_id="SINTETICO-BR-FN-R01",
        sistema_espacial_id=sis_sar.id,
        bbox=[-61.34, 2.13, -61.08, 2.38],
        classificacao=ClassificacaoCena.RESTRITA.value,
        origem_restricao="OPERACAO_SINTETICA_CONFIDENCIAL",
        cog_bucket="cog-restrita",
        cog_key="sar/2026/11/sintetico_br_fn_r01.cog.tif",
        thumbnail_key="thumbs/restrita/sintetico_br_fn_r01.png",
    )
    cena_restrita.sistema_espacial = sis_sar
    cena_restrita.bbox_grade_05, _ = calcular_envelope_grade_05(cena_restrita.bbox)

    desc = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000003"),
        email="solicitante.desc@sintetico.cope.gov.br",
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
        cenas_restritas_autorizadas_ids=[],
    )
    engenheiro = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000005"),
        email="engenheiro@sintetico.cope.gov.br",
        perfil=PerfilUsuario.ENGENHEIRO_COPE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
    )

    db_fake = _FakeDbFila(
        sistemas=[sis_sar],
        cenas=[cena_restrita],
        usuarios=[desc, engenheiro],
        pedidos=[],
    )
    usuario_atual = {"u": desc}

    # Integra catálogo e obtenção por ID com o estado real em memória de desc.cenas_restritas_autorizadas_ids
    from app.core.exceptions import RecursoNaoEncontradoError
    from app.services.permissions import projetar_cena_para_usuario

    async def _fake_executar_stac(_db, usuario, _filtros):
        proj = projetar_cena_para_usuario(
            usuario,
            cena_restrita,
            sistema_codigo=sis_sar.codigo,
            tipo_sensor=sis_sar.tipo_sensor,
        )
        return (1, [proj]) if proj is not None else (0, [])

    async def _fake_obter_cena(_db, usuario, cena_id):
        if cena_id != cena_restrita.id:
            raise RecursoNaoEncontradoError("Cena não encontrada.")
        proj = projetar_cena_para_usuario(
            usuario,
            cena_restrita,
            sistema_codigo=sis_sar.codigo,
            tipo_sensor=sis_sar.tipo_sensor,
        )
        if proj is None:
            raise RecursoNaoEncontradoError("Cena não encontrada.")
        return cena_restrita, proj

    monkeypatch.setattr("app.api.v1.stac.executar_busca_cenas", _fake_executar_stac)
    monkeypatch.setattr("app.api.v1.cenas.obter_cena_projetada_por_id", _fake_obter_cena)

    async def _override_db():
        yield db_fake

    async def _override_user():
        return usuario_atual["u"]

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_active_user] = _override_user

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Antes da aprovação: zero-leak (404 no catálogo, 0 itens no stac/search e 404 no quicklook)
            r_antes = await client.get(f"/api/v1/cenas/{cena_restrita.id}")
            assert r_antes.status_code == 404

            r_stac_antes = await client.post("/api/v1/stac/search", json={})
            assert r_stac_antes.status_code == 200
            assert r_stac_antes.json()["total"] == 0
            assert r_stac_antes.json()["itens"] == []

            r_tile_antes = await client.get(f"/api/v1/tiles/{cena_restrita.id}/quicklook.png")
            assert r_tile_antes.status_code == 404

            # Tentativa direta de abrir LIBERACAO_ACESSO com UUID restrito retorna 404 (anti-enumeração)
            r_pedido_neg = await client.post(
                "/api/v1/pedidos",
                json={
                    "modalidade": "LIBERACAO_ACESSO",
                    "cena_stac_id": str(cena_restrita.id),
                    "justificativa": "Necessário para inspeção técnica autorizada da área norte.",
                },
            )
            assert r_pedido_neg.status_code == 404

            # Pedido LIBERACAO_ACESSO já existente na fila do COPE
            agora = datetime.now(timezone.utc)
            pedido_id = uuid4()
            db_fake.pedidos.append(
                PedidoImageamento(
                    id=pedido_id,
                    protocolo="COPE-2026-LIBTEST",
                    solicitante_id=desc.id,
                    engenheiro_responsavel_id=None,
                    sistema_espacial_id=sis_sar.id,
                    cena_stac_id=cena_restrita.id,
                    modalidade=ModalidadePedido.LIBERACAO_ACESSO.value,
                    status=StatusPedido.AGUARDANDO_LIBERACAO.value,
                    status_stapi="pending",
                    prioridade=PrioridadePedido.ALTA.value,
                    justificativa="Pedido formal pré-existente para liberação nominal.",
                    parametros_solicitados={},
                    possui_cobertura_acervo_oculta=False,
                    historico=[],
                    criado_em=agora,
                    atualizado_em=agora,
                )
            )

            # Engenheiro COPE aprova liberação
            usuario_atual["u"] = engenheiro
            r_aprovar = await client.post(
                f"/api/v1/fila-cope/{pedido_id}/aprovar-liberacao",
                json={"observacao": "Autorização formal concedida após análise de missão."},
            )
            assert r_aprovar.status_code == 200
            assert r_aprovar.json()["status"] == "ENTREGUE"
            assert r_aprovar.json()["status_stapi"] == "completed"
            assert cena_restrita.id in desc.cenas_restritas_autorizadas_ids

            # Imediatamente após: cena desbloqueada em /cenas, /stac/search e /tiles
            usuario_atual["u"] = desc
            r_depois = await client.get(f"/api/v1/cenas/{cena_restrita.id}")
            assert r_depois.status_code == 200
            assert r_depois.json()["tipo_projecao"] == "COMPLETA"
            assert r_depois.json()["stac_id"] == cena_restrita.stac_id

            r_stac = await client.post("/api/v1/stac/search", json={})
            assert r_stac.status_code == 200
            assert r_stac.json()["itens"][0]["tipo_projecao"] == "COMPLETA"

            r_tile_depois = await client.get(f"/api/v1/tiles/{cena_restrita.id}/quicklook.png")
            assert r_tile_depois.status_code == 200
            assert r_tile_depois.headers["content-type"].startswith("image/png")
            assert r_tile_depois.content.startswith(b"\x89PNG")
    finally:
        app.dependency_overrides.clear()
