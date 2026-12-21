"""Testes de ingestão catalogada de COG leve via SpaceSystemConnector e segregação de buckets."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy.dialects import postgresql

from app.api.deps import get_current_active_user
from app.core.config import get_settings
from app.core.database import get_db
from app.main import app
from app.models.auditoria import LogAuditoria
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.pedido_imageamento import (
    ModalidadePedido,
    PedidoImageamento,
    PrioridadePedido,
    StatusPedido,
    mapear_status_para_stapi,
)
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta
from app.services.connectors.base import ResultadoGeracaoCOG
from app.services.connectors.mock import MockOperationalConnector
from app.services.storage_service import BucketRole, get_storage_service, reset_mock_storage
from tests.conftest import UsuarioFake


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
    def __init__(self, itens: list[Any]):
        self._itens = itens

    def scalars(self):
        return self

    def scalar_one_or_none(self):
        return self._itens[0] if self._itens else None


class _FakeDbIngestao:
    def __init__(self, *, sistema: _SistemaFake, solicitante: UsuarioFake, pedido: PedidoImageamento) -> None:
        self.sistema = sistema
        self.solicitante = solicitante
        self.pedido = pedido
        self.cenas_criadas: list[CenaStac] = []
        self.logs: list[LogAuditoria] = []

    def add(self, obj: Any) -> None:
        if isinstance(obj, CenaStac):
            self.cenas_criadas.append(obj)
        elif isinstance(obj, LogAuditoria):
            self.logs.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def execute(self, stmt: Any) -> _FakeResult:
        sql_txt = str(stmt)
        params = dict(stmt.compile(dialect=postgresql.dialect()).params)
        if "FROM pedidos_imageamento" in sql_txt:
            for v in params.values():
                if isinstance(v, UUID) and v == self.pedido.id:
                    return _FakeResult([self.pedido])
            return _FakeResult([])
        if "FROM sistemas_espaciais" in sql_txt:
            for v in params.values():
                if isinstance(v, UUID) and v == self.sistema.id:
                    return _FakeResult([self.sistema])
            return _FakeResult([])
        if "FROM cenas_stac" in sql_txt:
            for v in params.values():
                if isinstance(v, str) and any(c.stac_id == v for c in self.cenas_criadas):
                    return _FakeResult([c.id for c in self.cenas_criadas if c.stac_id == v])
            return _FakeResult([])
        if "FROM usuarios" in sql_txt:
            for v in params.values():
                if isinstance(v, UUID) and v == self.solicitante.id:
                    return _FakeResult([self.solicitante])
            return _FakeResult([])
        return _FakeResult([])


def _pedido_em_coleta(solicitante_id: UUID, sistema_id: UUID, status: StatusPedido = StatusPedido.EM_COLETA) -> PedidoImageamento:
    agora = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    return PedidoImageamento(
        id=uuid4(),
        protocolo=f"COPE-2026-{uuid4().hex[:6].upper()}",
        solicitante_id=solicitante_id,
        engenheiro_responsavel_id=None,
        sistema_espacial_id=sistema_id,
        cena_stac_id=None,
        modalidade=ModalidadePedido.NOVA_COLETA.value,
        status=status.value,
        status_stapi=mapear_status_para_stapi(status),
        prioridade=PrioridadePedido.ALTA.value,
        finalidade="Mapeamento sintético",
        orgao_demandante="Unidade Alpha",
        geometria_aoi=None,
        bbox_aoi=[-48.10, -15.90, -47.70, -15.60],
        janela_inicio=agora,
        janela_fim=agora + timedelta(days=2),
        justificativa="Justificativa sintética para conclusão de coleta.",
        motivo_rejeicao=None,
        parametros_solicitados={},
        possui_cobertura_acervo_oculta=False,
        ordem_externa_zona3_id="Z3-MOCK-ABC12345" if status == StatusPedido.EM_COLETA else None,
        historico=[],
        criado_em=agora,
        atualizado_em=agora,
    )


async def test_concluir_ingestao_cog_aberta_e_restrita_em_buckets_segregados() -> None:
    reset_mock_storage()
    settings = get_settings()
    storage = get_storage_service(settings)

    sistema = _SistemaFake(
        id=UUID("aaaaaaaa-0000-4000-8000-000000000002"),
        codigo="COPE-SAR-X1",
        nome="Missão SAR Sintética X1",
        tipo_sensor="SAR",
    )
    solicitante = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000001"),
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.SILENCIOSO.value,
        cenas_restritas_autorizadas_ids=[],
    )
    engenheiro = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000005"),
        email="engenheiro@sintetico.cope.gov.br",
        perfil=PerfilUsuario.ENGENHEIRO_COPE.value,
        status_conta=StatusConta.ATIVA.value,
    )

    # 1) Ingestão ABERTA -> bucket cog-aberta
    pedido_aberta = _pedido_em_coleta(solicitante.id, sistema.id)
    db_aberta = _FakeDbIngestao(sistema=sistema, solicitante=solicitante, pedido=pedido_aberta)

    async def _override_user():
        return engenheiro

    app.dependency_overrides[get_current_active_user] = _override_user
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            app.dependency_overrides[get_db] = lambda: db_aberta
            r_ab = await client.post(
                f"/api/v1/fila-cope/{pedido_aberta.id}/concluir-ingestao",
                json={"classificacao": "ABERTA"},
            )
            assert r_ab.status_code == 200
            body_ab = r_ab.json()
            assert body_ab["dado_bruto_preservado_zona3"] is True
            assert body_ab["pedido"]["status"] == "ENTREGUE"
            assert body_ab["pedido"]["status_stapi"] == "completed"
            cena_ab = body_ab["cena_catalogada"]
            assert cena_ab["cog_bucket"] == settings.S3_BUCKET_COG_ABERTA
            assert len(cena_ab["file_checksum_sha256"]) == 64
            assert db_aberta.cenas_criadas[0].referencia_bruta_zona3.startswith("zona3://bruto/")
            assert storage.existe_objeto(BucketRole.COG_ABERTA, cena_ab["cog_key"]) is True

            # 2) Ingestão RESTRITA -> bucket cog-restrita + autorização nominal ao solicitante
            pedido_restrita = _pedido_em_coleta(solicitante.id, sistema.id)
            db_restrita = _FakeDbIngestao(sistema=sistema, solicitante=solicitante, pedido=pedido_restrita)
            app.dependency_overrides[get_db] = lambda: db_restrita

            r_sem_origem = await client.post(
                f"/api/v1/fila-cope/{pedido_restrita.id}/concluir-ingestao",
                json={"classificacao": "RESTRITA"},
            )
            assert r_sem_origem.status_code == 400

            r_res = await client.post(
                f"/api/v1/fila-cope/{pedido_restrita.id}/concluir-ingestao",
                json={
                    "classificacao": "RESTRITA",
                    "origem_restricao": "DEMANDA_OPERACIONAL_SINTETICA_B3",
                    "autorizar_solicitante_automaticamente": True,
                },
            )
            assert r_res.status_code == 200
            cena_res = r_res.json()["cena_catalogada"]
            assert cena_res["cog_bucket"] == settings.S3_BUCKET_COG_RESTRITA
            assert storage.existe_objeto(BucketRole.COG_RESTRITA, cena_res["cog_key"]) is True
            assert UUID(cena_res["id"]) in solicitante.cenas_restritas_autorizadas_ids
            assert len(db_restrita.cenas_criadas[0].bbox_grade_05) == 4
    finally:
        app.dependency_overrides.clear()


async def test_ingestao_bloqueia_status_invalido_e_violacao_bucket(monkeypatch) -> None:
    sistema = _SistemaFake(
        id=UUID("aaaaaaaa-0000-4000-8000-000000000002"),
        codigo="COPE-SAR-X1",
        nome="Missão SAR Sintética X1",
        tipo_sensor="SAR",
    )
    solicitante = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000001"),
        perfil=PerfilUsuario.SOLICITANTE.value,
        status_conta=StatusConta.ATIVA.value,
    )
    engenheiro = UsuarioFake(
        id=UUID("bbbbbbbb-0000-4000-8000-000000000005"),
        perfil=PerfilUsuario.ENGENHEIRO_COPE.value,
        status_conta=StatusConta.ATIVA.value,
    )

    pedido_aprovado = _pedido_em_coleta(solicitante.id, sistema.id, status=StatusPedido.APROVADO)
    db_aprovado = _FakeDbIngestao(sistema=sistema, solicitante=solicitante, pedido=pedido_aprovado)

    async def _override_user():
        return engenheiro

    app.dependency_overrides[get_current_active_user] = _override_user
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            app.dependency_overrides[get_db] = lambda: db_aprovado
            r_409 = await client.post(
                f"/api/v1/fila-cope/{pedido_aprovado.id}/concluir-ingestao",
                json={"classificacao": "ABERTA"},
            )
            assert r_409.status_code == 409
            assert r_409.json()["codigo_erro"] == "TRANSICAO_ESTADO_INVALIDA"

            # Conector malicioso retornando bucket cog-aberta para cena RESTRITA -> 403 fail-closed
            class _ConectorBucketErrado(MockOperationalConnector):
                async def solicitar_publicacao_cog_leve(self, *, referencia_bruta_zona3: str, bucket_destino: str) -> ResultadoGeracaoCOG:
                    res = await super().solicitar_publicacao_cog_leve(
                        referencia_bruta_zona3=referencia_bruta_zona3,
                        bucket_destino=bucket_destino,
                    )
                    return ResultadoGeracaoCOG(
                        bucket_destino="cog-aberta",
                        cog_key=res.cog_key,
                        file_checksum_sha256=res.file_checksum_sha256,
                        tamanho_estimado_mb=res.tamanho_estimado_mb,
                    )

            monkeypatch.setattr(
                "app.api.v1.fila_cope.get_space_connector",
                lambda _settings=None: _ConectorBucketErrado(),
            )
            pedido_coleta = _pedido_em_coleta(solicitante.id, sistema.id, status=StatusPedido.EM_COLETA)
            db_coleta = _FakeDbIngestao(sistema=sistema, solicitante=solicitante, pedido=pedido_coleta)
            app.dependency_overrides[get_db] = lambda: db_coleta

            r_bucket = await client.post(
                f"/api/v1/fila-cope/{pedido_coleta.id}/concluir-ingestao",
                json={
                    "classificacao": "RESTRITA",
                    "origem_restricao": "SIGILO_OPERACIONAL_SINTETICO",
                },
            )
            assert r_bucket.status_code == 403
            assert r_bucket.json()["codigo_erro"] == "VIOLACAO_SEGREGACAO_BUCKET"
    finally:
        app.dependency_overrides.clear()
