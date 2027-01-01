"""Testes da Fase 2 do Painel de Indicadores (GET /api/v1/indicadores)."""

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy.dialects import postgresql

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.main import app
from app.models.auditoria import (
    AlertaSeguranca,
    DecisaoAuditoria,
    LogAuditoria,
    SeveridadeAlerta,
    StatusAlerta,
)
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.models.job_entrega import JobEntrega, ModoEntrega, PerfilEntrega, StatusJobEntrega
from app.models.pedido_imageamento import (
    ModalidadePedido,
    PedidoImageamento,
    PrioridadePedido,
    StatusPedido,
    mapear_status_para_stapi,
)
from app.models.sistema_espacial import SistemaEspacial
from app.models.usuario import EscopoDescobertaRestrita, PerfilUsuario, StatusConta, Usuario


class _FakeResult:
    def __init__(self, itens: list[Any], scalar_val: Any = None) -> None:
        self._itens = itens
        self._scalar_val = scalar_val

    def unique(self):
        return self

    def scalars(self):
        return self

    def all(self):
        return self._itens

    def scalar_one(self):
        return self._scalar_val if self._scalar_val is not None else self._itens[0]

    def scalar_one_or_none(self):
        return self._itens[0] if self._itens else None


class _FakeDbIndicadores:
    def __init__(
        self,
        *,
        usuarios: list[Usuario] | None = None,
        sistemas: list[SistemaEspacial] | None = None,
        cenas: list[CenaStac] | None = None,
        pedidos: list[PedidoImageamento] | None = None,
        jobs: list[JobEntrega] | None = None,
        alertas: list[AlertaSeguranca] | None = None,
        logs: list[LogAuditoria] | None = None,
    ) -> None:
        self.usuarios = list(usuarios or [])
        self.sistemas = list(sistemas or [])
        self.cenas = list(cenas or [])
        self.pedidos = list(pedidos or [])
        self.jobs = list(jobs or [])
        self.alertas = list(alertas or [])
        self.logs = list(logs or [])
        self.commits = 0

    def add(self, obj: Any) -> None:
        if isinstance(obj, LogAuditoria):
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

        if "FROM usuarios" in sql_txt:
            for k, v in params.items():
                if k.startswith("id_") and isinstance(v, UUID):
                    return _FakeResult([u for u in self.usuarios if u.id == v])
                if k.startswith("email_") and isinstance(v, str):
                    return _FakeResult([u for u in self.usuarios if u.email == v])
            return _FakeResult(list(self.usuarios))

        if "FROM sistemas_espaciais" in sql_txt:
            return _FakeResult(sorted(self.sistemas, key=lambda s: s.codigo))

        if "FROM cenas_stac" in sql_txt:
            return _FakeResult(list(self.cenas))

        if "FROM pedidos_imageamento" in sql_txt:
            return _FakeResult(list(self.pedidos))

        if "FROM jobs_entrega" in sql_txt:
            return _FakeResult(list(self.jobs))

        if "FROM alertas_seguranca" in sql_txt:
            return _FakeResult(list(self.alertas))

        if "FROM logs_auditoria" in sql_txt:
            return _FakeResult(list(self.logs))

        return _FakeResult([])


def _settings_test() -> Settings:
    return Settings(
        APP_ENV="test",
        AUTH_MODE="DEV_AUTH_SWITCH",
        S3_STORAGE_MODE="mock",
        TITILER_MODE="mock",
        OPERATIONAL_CONNECTOR_MODE="mock",
        ACCOUNT_INACTIVITY_DAYS_THRESHOLD=90,
        ADMIN_ACTIVE_ALERT_THRESHOLD=2,
    )


def _criar_usuario(
    email: str,
    perfil: PerfilUsuario,
    *,
    organizacao: str = "Unidade Sintética",
    status_conta: StatusConta = StatusConta.ATIVA,
    cenas_autorizadas: list[UUID] | None = None,
    ultimo_acesso_em: datetime | None = None,
) -> Usuario:
    agora = datetime.now(timezone.utc)
    return Usuario(
        id=uuid4(),
        email=email,
        nome=email.split("@")[0].replace(".", " ").title(),
        organizacao=organizacao,
        perfil=perfil.value,
        status_conta=status_conta.value,
        escopo_descoberta_restrita=EscopoDescobertaRestrita.DESCOBERTA_LIBERACAO.value,
        cenas_restritas_autorizadas_ids=list(cenas_autorizadas or []),
        oidc_subject=None,
        ultimo_acesso_em=ultimo_acesso_em,
        criado_em=agora - timedelta(days=150),
        atualizado_em=agora,
    )


def _criar_sistema(
    codigo: str,
    nome: str,
    tipo_sensor: str,
    *,
    operador: str = "COPE-DEV",
    parametros_conector: dict[str, Any] | None = None,
    ativo: bool = True,
) -> SistemaEspacial:
    agora = datetime.now(timezone.utc)
    return SistemaEspacial(
        id=uuid4(),
        codigo=codigo,
        nome=nome,
        tipo_sensor=tipo_sensor,
        operador=operador,
        polarizacoes_bandas_suportadas=["VV", "VH"] if tipo_sensor == "SAR" else ["R", "G", "B"],
        resolucao_espacial_m=Decimal("1.50"),
        suporta_nova_coleta=True,
        conector_chave="mock",
        parametros_conector=dict(parametros_conector or {}),
        ativo=ativo,
        criado_em=agora,
        atualizado_em=agora,
    )


def _criar_cena(
    *,
    stac_id: str,
    sistema: SistemaEspacial,
    classificacao: ClassificacaoCena,
    data_aquisicao: datetime,
    bbox: list[float],
    regiao: str,
    checksum: str,
) -> CenaStac:
    return CenaStac(
        id=uuid4(),
        stac_id=stac_id,
        sistema_espacial_id=sistema.id,
        data_aquisicao=data_aquisicao,
        geometria=None,
        bbox=bbox,
        envelope_grade_05=None,
        bbox_grade_05=[-62.0, 2.0, -61.0, 2.5],
        classificacao=classificacao.value,
        origem_restricao="DIRETRIZ_RESTRITA_SINTETICA"
        if classificacao == ClassificacaoCena.RESTRITA
        else None,
        cog_bucket="cog-restrita"
        if classificacao == ClassificacaoCena.RESTRITA
        else "cog-aberta",
        cog_key=f"sintetico/{stac_id.lower()}.cog.tif",
        thumbnail_key=f"thumbs/{stac_id.lower()}.png",
        file_checksum_sha256=checksum,
        polarizacoes_disponiveis=["VV", "VH"],
        tamanho_estimado_mb=Decimal("180.00"),
        metadados_stac={"regiao": regiao},
        referencia_bruta_zona3=f"zona3://bruto/{stac_id.lower()}.safe",
        criado_em=data_aquisicao,
        atualizado_em=data_aquisicao,
    )


def _criar_pedido(
    *,
    protocolo: str,
    solicitante_id: UUID,
    sistema_id: UUID | None,
    cena_id: UUID | None,
    modalidade: ModalidadePedido,
    status: StatusPedido,
    prioridade: PrioridadePedido,
    orgao: str,
    criado_em: datetime,
    possui_cobertura_oculta: bool = False,
    bbox_aoi: list[float] | None = None,
    historico: list[dict[str, Any]] | None = None,
    finalidade: str | None = "Monitoramento Sintético",
    ordem_externa_zona3_id: str | None = None,
) -> PedidoImageamento:
    hist = historico or [
        {
            "status_anterior": None,
            "status_novo": status.value,
            "status_stapi": mapear_status_para_stapi(status),
            "em_utc": criado_em.isoformat(),
            "ator_id": str(solicitante_id),
            "observacao": "Registro inicial sintético.",
            "visivel_solicitante": True,
        }
    ]
    return PedidoImageamento(
        id=uuid4(),
        protocolo=protocolo,
        solicitante_id=solicitante_id,
        engenheiro_responsavel_id=None,
        sistema_espacial_id=sistema_id,
        cena_stac_id=cena_id,
        modalidade=modalidade.value,
        status=status.value,
        status_stapi=mapear_status_para_stapi(status),
        prioridade=prioridade.value,
        finalidade=finalidade,
        orgao_demandante=orgao,
        geometria_aoi=None,
        bbox_aoi=bbox_aoi,
        janela_inicio=criado_em,
        janela_fim=criado_em + timedelta(days=5),
        justificativa="Justificativa sintética para cálculo dos indicadores.",
        motivo_rejeicao="Sem cobertura" if status == StatusPedido.REJEITADO else None,
        parametros_solicitados={},
        possui_cobertura_acervo_oculta=possui_cobertura_oculta,
        ordem_externa_zona3_id=ordem_externa_zona3_id,
        historico=hist,
        criado_em=criado_em,
        atualizado_em=criado_em + timedelta(hours=1),
    )


def _criar_job(
    *,
    solicitante_id: UUID,
    cena_id: UUID,
    pedido_id: UUID | None,
    modo: ModoEntrega,
    status: StatusJobEntrega,
    criado_em: datetime,
    sha256: str | None,
) -> JobEntrega:
    return JobEntrega(
        id=uuid4(),
        protocolo_entrega=f"ENT-{uuid4().hex[:8].upper()}",
        solicitante_id=solicitante_id,
        cena_stac_id=cena_id,
        pedido_id=pedido_id,
        perfil_entrega=PerfilEntrega.OPERACIONAL_COG_16BIT.value,
        modo_entrega=modo.value,
        polarizacoes_selecionadas=["VV"],
        geometria_aoi_recorte=None,
        bbox_aoi_recorte=None,
        status=status.value,
        tamanho_original_referencia_mb=Decimal("200.00"),
        tamanho_estimado_mb=Decimal("80.00"),
        economia_banda_pct=Decimal("60.00"),
        staging_bucket="staging-deliveries",
        staging_key=f"entregas/{uuid4().hex}.cog.tif",
        content_type="image/tiff",
        tamanho_bytes=1024,
        expira_em_utc=criado_em + timedelta(hours=48),
        sha256_pacote=sha256,
        marca_dagua_rastreio_id=f"WM-{uuid4().hex[:12].upper()}",
        referencia_bruta_zona3=None,
        destino_sftp_referencia=None,
        downloads_realizados=0,
        mensagem_erro=None,
        parametros_execucao={},
        criado_em=criado_em,
        concluido_em=criado_em + timedelta(minutes=10)
        if status in {StatusJobEntrega.PRONTO, StatusJobEntrega.EXPIRADO}
        else None,
        atualizado_em=criado_em,
    )


def _montar_cenario_base():
    agora = datetime.now(timezone.utc)

    sis_sar = _criar_sistema("COPE-SAR-X1", "Missão SAR X1", "SAR")
    sis_opt = _criar_sistema("COPE-OPT-BR1", "Missão Óptica BR1", "OPTICO")
    sis_com = _criar_sistema(
        "COM-PLANET-DEV",
        "Missão Comercial Sintética",
        "OPTICO",
        operador="Fornecedor Comercial (Sintético)",
        parametros_conector={"comercial": True},
    )

    cena_aberta = _criar_cena(
        stac_id="SINT-ABERTA-DF-01",
        sistema=sis_opt,
        classificacao=ClassificacaoCena.ABERTA,
        data_aquisicao=agora - timedelta(days=3),
        bbox=[-48.0, -15.9, -47.7, -15.6],
        regiao="Distrito Federal (Sintético)",
        checksum="a" * 64,
    )
    cena_restrita_aut = _criar_cena(
        stac_id="SINT-REST-AUT-02",
        sistema=sis_sar,
        classificacao=ClassificacaoCena.RESTRITA,
        data_aquisicao=agora - timedelta(days=5),
        bbox=[-60.3, -3.2, -59.8, -2.9],
        regiao="Amazônia Autorizada (Sintético)",
        checksum="b" * 64,
    )
    cena_restrita_oculta = _criar_cena(
        stac_id="SINT-REST-SIGILO-99",
        sistema=sis_sar,
        classificacao=ClassificacaoCena.RESTRITA,
        data_aquisicao=agora - timedelta(days=2),
        bbox=[-61.34, 2.13, -61.08, 2.38],
        regiao="Fronteira Sigilosa Ultra (Sintético)",
        checksum="c" * 64,
    )
    cena_comercial = _criar_cena(
        stac_id="SINT-COM-SP-03",
        sistema=sis_com,
        classificacao=ClassificacaoCena.ABERTA,
        data_aquisicao=agora - timedelta(days=45),
        bbox=[-46.8, -23.7, -46.5, -23.4],
        regiao="Região Sudeste (Sintético)",
        checksum="d" * 64,
    )

    sol_a = _criar_usuario(
        "sol.a@sintetico.cope.gov.br",
        PerfilUsuario.SOLICITANTE,
        organizacao="Órgão Alpha",
        cenas_autorizadas=[cena_restrita_aut.id],
        ultimo_acesso_em=agora,
    )
    sol_b = _criar_usuario(
        "sol.b@sintetico.cope.gov.br",
        PerfilUsuario.SOLICITANTE,
        organizacao="Órgão Beta",
        ultimo_acesso_em=agora - timedelta(days=110),
    )
    eng = _criar_usuario(
        "eng@sintetico.cope.gov.br",
        PerfilUsuario.ENGENHEIRO_COPE,
        organizacao="COPE",
        ultimo_acesso_em=agora,
    )
    admin1 = _criar_usuario(
        "admin1@sintetico.cope.gov.br",
        PerfilUsuario.ADMIN,
        organizacao="TI/Governança",
        ultimo_acesso_em=agora,
    )
    admin2 = _criar_usuario(
        "admin2@sintetico.cope.gov.br",
        PerfilUsuario.ADMIN,
        organizacao="TI/Governança",
        ultimo_acesso_em=agora,
    )
    admin3 = _criar_usuario(
        "admin3@sintetico.cope.gov.br",
        PerfilUsuario.ADMIN,
        organizacao="TI/Governança",
        ultimo_acesso_em=agora,
    )
    inativo = _criar_usuario(
        "inativo@sintetico.cope.gov.br",
        PerfilUsuario.SOLICITANTE,
        status_conta=StatusConta.INATIVA,
        ultimo_acesso_em=agora - timedelta(days=100),
    )
    bloqueado = _criar_usuario(
        "bloqueado@sintetico.cope.gov.br",
        PerfilUsuario.SOLICITANTE,
        status_conta=StatusConta.BLOQUEADA,
        ultimo_acesso_em=agora - timedelta(days=10),
    )

    t0 = agora - timedelta(days=4)
    p_sol_a_oculta = _criar_pedido(
        protocolo="COPE-2026-A001",
        solicitante_id=sol_a.id,
        sistema_id=sis_sar.id,
        cena_id=None,
        modalidade=ModalidadePedido.NOVA_COLETA,
        status=StatusPedido.TRIAGEM,
        prioridade=PrioridadePedido.ALTA,
        orgao="Órgão Alpha",
        criado_em=t0,
        possui_cobertura_oculta=True,
        bbox_aoi=[-48.1, -15.9, -47.7, -15.6],
        historico=[
            {
                "status_anterior": None,
                "status_novo": StatusPedido.SOLICITADO.value,
                "status_stapi": "received",
                "em_utc": t0.isoformat(),
                "ator_id": str(sol_a.id),
                "observacao": "Abertura.",
                "visivel_solicitante": True,
            },
            {
                "status_anterior": StatusPedido.SOLICITADO.value,
                "status_novo": StatusPedido.TRIAGEM.value,
                "status_stapi": "pending",
                "em_utc": (t0 + timedelta(hours=2)).isoformat(),
                "ator_id": str(eng.id),
                "observacao": "Em triagem.",
                "visivel_solicitante": True,
            },
        ],
    )
    p_sol_a_entregue = _criar_pedido(
        protocolo="COPE-2026-A002",
        solicitante_id=sol_a.id,
        sistema_id=sis_opt.id,
        cena_id=cena_aberta.id,
        modalidade=ModalidadePedido.ATENDIMENTO_ACERVO,
        status=StatusPedido.ENTREGUE,
        prioridade=PrioridadePedido.MEDIA,
        orgao="Órgão Alpha",
        criado_em=agora - timedelta(days=6),
        historico=[
            {
                "status_anterior": None,
                "status_novo": StatusPedido.SOLICITADO.value,
                "status_stapi": "received",
                "em_utc": (agora - timedelta(days=6)).isoformat(),
                "ator_id": str(sol_a.id),
                "observacao": "Abertura.",
                "visivel_solicitante": True,
            },
            {
                "status_anterior": StatusPedido.SOLICITADO.value,
                "status_novo": StatusPedido.TRIAGEM.value,
                "status_stapi": "pending",
                "em_utc": (agora - timedelta(days=6) + timedelta(hours=1)).isoformat(),
                "ator_id": str(eng.id),
                "observacao": "Triagem.",
                "visivel_solicitante": True,
            },
            {
                "status_anterior": StatusPedido.TRIAGEM.value,
                "status_novo": StatusPedido.APROVADO.value,
                "status_stapi": "accepted",
                "em_utc": (agora - timedelta(days=6) + timedelta(hours=3)).isoformat(),
                "ator_id": str(eng.id),
                "observacao": "Aprovado.",
                "visivel_solicitante": True,
            },
            {
                "status_anterior": StatusPedido.APROVADO.value,
                "status_novo": StatusPedido.ENTREGUE.value,
                "status_stapi": "completed",
                "em_utc": (agora - timedelta(days=6) + timedelta(hours=6)).isoformat(),
                "ator_id": str(eng.id),
                "observacao": "Entregue.",
                "visivel_solicitante": True,
            },
        ],
    )
    p_sol_b_concorrente = _criar_pedido(
        protocolo="COPE-2026-B001",
        solicitante_id=sol_b.id,
        sistema_id=sis_sar.id,
        cena_id=None,
        modalidade=ModalidadePedido.NOVA_COLETA,
        status=StatusPedido.EM_COLETA,
        prioridade=PrioridadePedido.CRITICA,
        orgao="Órgão Beta",
        criado_em=t0 + timedelta(hours=1),
        bbox_aoi=[-48.0, -15.8, -47.6, -15.5],
    )
    p_sol_b_restrita = _criar_pedido(
        protocolo="COPE-2026-B002",
        solicitante_id=sol_b.id,
        sistema_id=sis_sar.id,
        cena_id=cena_restrita_oculta.id,
        modalidade=ModalidadePedido.LIBERACAO_ACESSO,
        status=StatusPedido.AGUARDANDO_LIBERACAO,
        prioridade=PrioridadePedido.ALTA,
        orgao="Órgão Beta",
        criado_em=agora - timedelta(days=1),
    )
    p_antigo_comercial = _criar_pedido(
        protocolo="COPE-2026-C001",
        solicitante_id=sol_b.id,
        sistema_id=sis_com.id,
        cena_id=cena_comercial.id,
        modalidade=ModalidadePedido.ATENDIMENTO_ACERVO,
        status=StatusPedido.REJEITADO,
        prioridade=PrioridadePedido.BAIXA,
        orgao="Órgão Gama",
        criado_em=agora - timedelta(days=45),
    )

    job_sol_a = _criar_job(
        solicitante_id=sol_a.id,
        cena_id=cena_aberta.id,
        pedido_id=p_sol_a_entregue.id,
        modo=ModoEntrega.CLIP_AND_SHIP,
        status=StatusJobEntrega.PRONTO,
        criado_em=agora - timedelta(days=2),
        sha256="1" * 64,
    )
    job_sol_b_restrito = _criar_job(
        solicitante_id=sol_b.id,
        cena_id=cena_restrita_oculta.id,
        pedido_id=p_sol_b_restrita.id,
        modo=ModoEntrega.DOWNLOAD_COMPLETO,
        status=StatusJobEntrega.PRONTO,
        criado_em=agora - timedelta(days=1),
        sha256="9" * 64,
    )

    alerta_aberto = AlertaSeguranca(
        id=uuid4(),
        codigo_incidente="ETIR-20261201-AAA11111",
        criado_em=agora - timedelta(days=2),
        severidade=SeveridadeAlerta.ALTA.value,
        categoria_etir="VIOLACAO_SEGREGACAO_FUNCOES_ADMIN",
        status=StatusAlerta.ABERTO.value,
        usuario_id=admin1.id,
        ip_origem="127.0.0.1",
        resumo_ptbr="Alerta aberto sintético.",
        logs_relacionados_ids=[],
        evidencias={},
    )
    alerta_resolvido = AlertaSeguranca(
        id=uuid4(),
        codigo_incidente="ETIR-20261201-BBB22222",
        criado_em=agora - timedelta(days=3),
        severidade=SeveridadeAlerta.MEDIA.value,
        categoria_etir="ACESSO_FORA_ESCOPO",
        status=StatusAlerta.ENCERRADO.value,
        usuario_id=sol_b.id,
        ip_origem="127.0.0.1",
        resumo_ptbr="Alerta resolvido sintético.",
        logs_relacionados_ids=[],
        evidencias={},
    )
    alerta_antigo = AlertaSeguranca(
        id=uuid4(),
        codigo_incidente="ETIR-20261001-CCC33333",
        criado_em=agora - timedelta(days=60),
        severidade=SeveridadeAlerta.CRITICA.value,
        categoria_etir="PICO_DOWNLOAD_RECORTE",
        status=StatusAlerta.ABERTO.value,
        usuario_id=sol_b.id,
        ip_origem="127.0.0.1",
        resumo_ptbr="Alerta antigo fora de 30d.",
        logs_relacionados_ids=[],
        evidencias={},
    )

    log_ok = LogAuditoria(
        id=uuid4(),
        ocorrido_em=agora - timedelta(days=1),
        correlation_id="corr-ok",
        usuario_id=sol_a.id,
        perfil_snapshot=PerfilUsuario.SOLICITANTE.value,
        status_conta_snapshot=StatusConta.ATIVA.value,
        ip_origem="127.0.0.1",
        user_agent="pytest",
        acao="CATALOGO_LISTAR_CENAS",
        recurso_tipo="CATALOGO_STAC",
        decisao=DecisaoAuditoria.PERMITIDO.value,
        motivo_codigo="CONSULTA_PROJETADA",
        detalhes={},
        hash_evento_sha256="e" * 64,
    )
    log_neg = LogAuditoria(
        id=uuid4(),
        ocorrido_em=agora - timedelta(days=1),
        correlation_id="corr-neg",
        usuario_id=admin1.id,
        perfil_snapshot=PerfilUsuario.ADMIN.value,
        status_conta_snapshot=StatusConta.ATIVA.value,
        ip_origem="127.0.0.1",
        user_agent="pytest",
        acao="CONTEUDO_DOWNLOAD_COG",
        recurso_tipo="CENA_STAC",
        decisao=DecisaoAuditoria.NEGADO.value,
        motivo_codigo="VIOLACAO_SEGREGACAO_ADMIN",
        detalhes={},
        hash_evento_sha256="f" * 64,
    )

    db_fake = _FakeDbIndicadores(
        usuarios=[sol_a, sol_b, eng, admin1, admin2, admin3, inativo, bloqueado],
        sistemas=[sis_sar, sis_opt, sis_com],
        cenas=[cena_aberta, cena_restrita_aut, cena_restrita_oculta, cena_comercial],
        pedidos=[
            p_sol_a_oculta,
            p_sol_a_entregue,
            p_sol_b_concorrente,
            p_sol_b_restrita,
            p_antigo_comercial,
        ],
        jobs=[job_sol_a, job_sol_b_restrito],
        alertas=[alerta_aberto, alerta_resolvido, alerta_antigo],
        logs=[log_ok, log_neg],
    )
    return {
        "db": db_fake,
        "sol_a": sol_a,
        "sol_b": sol_b,
        "eng": eng,
        "admin1": admin1,
        "inativo": inativo,
        "bloqueado": bloqueado,
        "cena_aberta": cena_aberta,
        "cena_restrita_aut": cena_restrita_aut,
        "cena_restrita_oculta": cena_restrita_oculta,
        "job_sol_b_restrito": job_sol_b_restrito,
    }


async def test_indicadores_fail_closed_nao_autenticado_inativa_e_bloqueada() -> None:
    ctx = _montar_cenario_base()
    db_fake: _FakeDbIndicadores = ctx["db"]

    async def _override_db():
        yield db_fake

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_settings] = _settings_test
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_sem = await client.get("/api/v1/indicadores")
            assert r_sem.status_code == 401
            assert r_sem.json()["codigo_erro"] == "NAO_AUTENTICADO"

            r_jwt = await client.get(
                "/api/v1/indicadores",
                headers={"Authorization": "Bearer token-invalido"},
            )
            assert r_jwt.status_code == 401
            assert r_jwt.json()["codigo_erro"] == "NAO_AUTENTICADO"

            r_inat = await client.get(
                "/api/v1/indicadores",
                headers={"X-Dev-User-Id": str(ctx["inativo"].id)},
            )
            assert r_inat.status_code == 403
            assert r_inat.json()["codigo_erro"] == "CONTA_NAO_ATIVA"

            r_bloq = await client.get(
                "/api/v1/indicadores",
                headers={"X-Dev-User-Id": str(ctx["bloqueado"].id)},
            )
            assert r_bloq.status_code == 403
            assert r_bloq.json()["codigo_erro"] == "CONTA_NAO_ATIVA"
            assert any(
                a.categoria_etir == "TENTATIVA_ACESSO_CONTA_BLOQUEADA"
                for a in db_fake.alertas
            )
    finally:
        app.dependency_overrides.clear()


async def test_indicadores_isolamento_zero_leak_solicitante() -> None:
    ctx = _montar_cenario_base()
    db_fake: _FakeDbIndicadores = ctx["db"]

    async def _override_db():
        yield db_fake

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_settings] = _settings_test
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get(
                "/api/v1/indicadores?periodo=30d&sensor=TODOS",
                headers={"X-Dev-User-Id": str(ctx["sol_a"].id)},
            )
            assert resp.status_code == 200
            data = resp.json()

            assert data["escopo_perfil"] == "SOLICITANTE"
            assert data["governanca_seguranca"] is None
            assert data["kpis"]["total_demandas"] == 2
            assert data["kpis"]["em_aberto"] == 1
            assert data["kpis"]["atendidas"] == 1
            # Zero canal lateral: p_sol_a_oculta possui_cobertura_acervo_oculta=True NÃO entra aqui
            assert data["kpis"]["duplicidades_evitadas"] == 1
            # Cena ABERTA + RESTRITA autorizada a sol_a + comercial (acervo total visível = 3)
            assert data["kpis"]["imagens_disponiveis_acervo"] == 3
            assert data["concorrentes_ativos"] == 0
            assert data["entregas"]["total_concluidas"] == 1
            assert data["entregas"]["por_modalidade"]["CLIP_AND_SHIP"] == 1

            texto = json.dumps(data, ensure_ascii=False)
            assert "COPE-2026-B001" not in texto
            assert "COPE-2026-B002" not in texto
            assert "Órgão Beta" not in texto
            assert ctx["cena_restrita_oculta"].stac_id not in texto
            assert str(ctx["cena_restrita_oculta"].id) not in texto
            assert ctx["cena_restrita_oculta"].file_checksum_sha256 not in texto
            assert "Fronteira Sigilosa Ultra" not in texto
    finally:
        app.dependency_overrides.clear()


async def test_indicadores_visao_operacional_engenheiro_cope() -> None:
    ctx = _montar_cenario_base()
    db_fake: _FakeDbIndicadores = ctx["db"]

    async def _override_db():
        yield db_fake

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_settings] = _settings_test
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get(
                "/api/v1/indicadores?periodo=30d&sensor=TODOS",
                headers={"X-Dev-User-Id": str(ctx["eng"].id)},
            )
            assert resp.status_code == 200
            data = resp.json()

            assert data["escopo_perfil"] == "ENGENHEIRO_COPE"
            assert data["governanca_seguranca"] is None
            assert data["kpis"]["total_demandas"] == 4
            assert data["kpis"]["em_aberto"] == 3
            assert data["kpis"]["atendidas"] == 1
            # Engenheiro vê atendimento pelo acervo (1) + cobertura oculta (1) = 2
            assert data["kpis"]["duplicidades_evitadas"] == 2
            assert data["kpis"]["imagens_disponiveis_acervo"] == 4
            assert data["concorrentes_ativos"] == 2
            assert data["tempos_por_etapa"]["ENTRADA"] == 1.5
            assert data["tempos_por_etapa"]["TRIAGEM"] == 2.0
            assert data["tempos_por_etapa"]["APROVADO"] == 3.0
            assert data["kpis"]["tempo_medio_entrega_horas"] == 6.0

            rec_entregue = next(
                r for r in data["rastreabilidade_recente"] if r["protocolo"] == "COPE-2026-A002"
            )
            assert rec_entregue["cena_vinculada"]["codigo"] == "SINT-ABERTA-DF-01"
            assert rec_entregue["status_integridade_entrega"] == "INTEGRIDADE_VERIFICADA"
            assert rec_entregue["marcos_concluidos"] == [
                "Abertura",
                "Triagem",
                "Aprovação",
                "Catalogada",
                "Entregue",
            ]
    finally:
        app.dependency_overrides.clear()


async def test_indicadores_visao_gerencial_e_governanca_admin_sem_vazar_restrita() -> None:
    ctx = _montar_cenario_base()
    db_fake: _FakeDbIndicadores = ctx["db"]

    async def _override_db():
        yield db_fake

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_settings] = _settings_test
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get(
                "/api/v1/indicadores?periodo=30d&sensor=TODOS",
                headers={"X-Dev-User-Id": str(ctx["admin1"].id)},
            )
            assert resp.status_code == 200
            data = resp.json()

            assert data["escopo_perfil"] == "ADMIN"
            # Apenas cenas ABERTA (SINT-ABERTA-DF-01 + SINT-COM-SP-03)
            assert data["kpis"]["imagens_disponiveis_acervo"] == 2

            gov = data["governanca_seguranca"]
            assert gov is not None
            assert gov["alertas_abertos"] == 1
            assert gov["alertas_resolvidos"] == 1
            assert gov["alertas_por_severidade"]["ALTA"] == 1
            assert gov["alertas_por_severidade"]["MEDIA"] == 1
            assert gov["alertas_por_categoria"]["VIOLACAO_SEGREGACAO_FUNCOES_ADMIN"] == 1
            assert gov["higiene_contas"]["admins_ativos"] == 3
            assert gov["higiene_contas"]["limite_admins"] == 2
            assert gov["higiene_contas"]["inativas_mais_90d"] == 1
            assert gov["higiene_contas"]["bloqueadas"] == 1
            assert gov["auditoria_periodo"]["total_eventos"] == 2
            assert gov["auditoria_periodo"]["autorizados"] == 1
            assert gov["auditoria_periodo"]["negados"] == 1

            rec_restrita = next(
                r for r in data["rastreabilidade_recente"] if r["protocolo"] == "COPE-2026-B002"
            )
            assert rec_restrita["cena_vinculada"] is None

            texto = json.dumps(data, ensure_ascii=False)
            for cena_r in (ctx["cena_restrita_aut"], ctx["cena_restrita_oculta"]):
                assert cena_r.stac_id not in texto
                assert cena_r.cog_key not in texto
                assert cena_r.thumbnail_key not in texto
                assert cena_r.file_checksum_sha256 not in texto
                assert cena_r.referencia_bruta_zona3 not in texto
            assert ctx["job_sol_b_restrito"].sha256_pacote not in texto
            assert "Fronteira Sigilosa Ultra" not in texto
    finally:
        app.dependency_overrides.clear()


async def test_indicadores_filtros_periodo_sensor_e_base_vazia() -> None:
    ctx = _montar_cenario_base()
    db_fake: _FakeDbIndicadores = ctx["db"]

    async def _override_db():
        yield db_fake

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_settings] = _settings_test
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_inval = await client.get(
                "/api/v1/indicadores?periodo=15d",
                headers={"X-Dev-User-Id": str(ctx["eng"].id)},
            )
            assert r_inval.status_code == 422

            r_tudo_com = await client.get(
                "/api/v1/indicadores?periodo=tudo&sensor=COMERCIAL",
                headers={"X-Dev-User-Id": str(ctx["eng"].id)},
            )
            assert r_tudo_com.status_code == 200
            d_com = r_tudo_com.json()
            assert d_com["kpis"]["total_demandas"] == 1
            assert d_com["kpis"]["rejeitadas"] == 1
            assert d_com["kpis"]["imagens_disponiveis_acervo"] == 1
            assert d_com["por_sensor"]["COMERCIAL"]["total_pedidos"] == 1
            assert d_com["por_sensor"]["COMERCIAL"]["total_cenas"] == 1

            r_7d_sar = await client.get(
                "/api/v1/indicadores?periodo=7d&sensor=SAR",
                headers={"X-Dev-User-Id": str(ctx["eng"].id)},
            )
            assert r_7d_sar.status_code == 200
            d_sar = r_7d_sar.json()
            assert d_sar["kpis"]["total_demandas"] == 3
            assert d_sar["por_sensor"]["SAR"]["total_cenas"] == 2
            assert all(s["tipo_sensor"] == "SAR" for s in d_sar["carga_sistemas"])
    finally:
        app.dependency_overrides.clear()

    # Base completamente vazia: zero divisões por zero
    db_vazio = _FakeDbIndicadores(usuarios=[ctx["eng"]])

    async def _override_db_vazio():
        yield db_vazio

    app.dependency_overrides[get_db] = _override_db_vazio
    app.dependency_overrides[get_settings] = _settings_test
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_vazio = await client.get(
                "/api/v1/indicadores?periodo=30d&sensor=TODOS",
                headers={"X-Dev-User-Id": str(ctx["eng"].id)},
            )
            assert r_vazio.status_code == 200
            dv = r_vazio.json()
            assert dv["kpis"]["total_demandas"] == 0
            assert dv["kpis"]["taxa_atendimento_pct"] == 0.0
            assert dv["kpis"]["taxa_aproveitamento_acervo_pct"] == 0.0
            assert dv["kpis"]["tempo_medio_entrega_horas"] is None
            assert dv["entregas"]["integridade_verificada_pct"] == 0.0
            assert dv["rastreabilidade_recente"] == []
            assert dv["governanca_seguranca"] is None
    finally:
        app.dependency_overrides.clear()
