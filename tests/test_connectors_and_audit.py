"""Testes do MockOperationalConnector (sem banco), PacoteIncidenteETIR e trigger append-only (PostGIS)."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.auditoria import DecisaoAuditoria, SeveridadeAlerta, StatusAlerta
from app.schemas.auditoria import AlertaSegurancaOut, LogAuditoriaOut
from app.services.audit_service import montar_pacote_incidente_etir, registrar_evento_auditoria
from app.services.connectors import MockOperationalConnector


async def test_mock_operational_connector_contrato_completo() -> None:
    conector = MockOperationalConnector(
        staging_bucket_padrao="staging-deliveries",
        staging_ttl_horas_padrao=48,
    )
    status = await conector.verificar_disponibilidade()
    assert status.modo == "mock"
    assert status.disponivel is True

    agora = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    janelas = await conector.simular_viabilidade_coleta(
        sistema_codigo="COPE-SAR-X1",
        geometria_geojson={"type": "Polygon", "coordinates": [[[-48, -16], [-47, -16], [-47, -15], [-48, -15], [-48, -16]]]},
        janela_inicio=agora,
        janela_fim=agora + timedelta(days=3),
    )
    assert len(janelas) >= 1
    assert janelas[0].probabilidade_nuvens_pct is None  # SAR ignora nuvens

    recibo = await conector.submeter_pedido_zona3(
        protocolo="COPE-2026-000123",
        sistema_codigo="COPE-SAR-X1",
        modalidade="NOVA_COLETA",
        payload={"sintetico": True},
    )
    assert recibo.ordem_externa_id.startswith("Z3-MOCK-")

    andamento = await conector.consultar_ordem_zona3(recibo.ordem_externa_id)
    assert andamento.referencia_bruta_zona3 is not None

    cog = await conector.solicitar_publicacao_cog_leve(
        referencia_bruta_zona3=andamento.referencia_bruta_zona3,
        bucket_destino="cog-aberta",
    )
    assert cog.bucket_destino == "cog-aberta"
    assert len(cog.file_checksum_sha256) == 64

    pedido_id = uuid4()
    destinatario_id = uuid4()
    staging = await conector.buscar_produto_para_staging(
        referencia_bruta_zona3=andamento.referencia_bruta_zona3,
        pedido_id=pedido_id,
        destinatario_id=destinatario_id,
        formato_produto="GeoTIFF-Tecnico",
    )
    assert staging.staging_bucket == "staging-deliveries"
    assert staging.ttl_horas == 48
    assert staging.dado_bruto_preservado_zona3 is True
    assert str(pedido_id) in staging.staging_key
    assert len(staging.checksum_sha256) == 64


def test_pacote_incidente_etir_integridade_deterministica() -> None:
    agora = datetime(2026, 12, 15, 18, 0, tzinfo=timezone.utc)
    log_id = uuid4()
    usuario_id = uuid4()

    alerta = AlertaSegurancaOut(
        id=uuid4(),
        codigo_incidente="ETIR-20261215-TESTE001",
        criado_em=agora,
        severidade=SeveridadeAlerta.ALTA,
        categoria_etir="VIOLACAO_SEGREGACAO_FUNCOES_ADMIN",
        status=StatusAlerta.ABERTO,
        usuario_id=usuario_id,
        ip_origem="127.0.0.1",
        resumo_ptbr="Tentativa de download restrito por ADMIN.",
        logs_relacionados_ids=[log_id],
        evidencias={"operacao": "DOWNLOAD_COG"},
    )
    log = LogAuditoriaOut(
        id=log_id,
        ocorrido_em=agora,
        correlation_id="corr-teste-001",
        usuario_id=usuario_id,
        perfil_snapshot="ADMIN",
        status_conta_snapshot="ATIVA",
        ip_origem="127.0.0.1",
        user_agent="pytest",
        acao="CONTEUDO_DOWNLOAD_COG",
        recurso_tipo="CENA_STAC",
        recurso_id=str(uuid4()),
        classificacao_recurso="RESTRITA",
        decisao=DecisaoAuditoria.NEGADO,
        motivo_codigo="VIOLACAO_SEGREGACAO_ADMIN",
        detalhes={"operacao": "DOWNLOAD_COG"},
        hash_evento_sha256="a" * 64,
    )

    pacote_1 = montar_pacote_incidente_etir(alerta=alerta, logs=[log])
    pacote_2 = montar_pacote_incidente_etir(alerta=alerta, logs=[log])
    assert pacote_1.manifesto_integridade_sha256 == pacote_2.manifesto_integridade_sha256
    assert len(pacote_1.manifesto_integridade_sha256) == 64


async def test_logs_auditoria_append_only_no_postgis(postgis_session: AsyncSession) -> None:
    log = await registrar_evento_auditoria(
        postgis_session,
        correlation_id="corr-append-only-test",
        usuario_id=None,
        perfil_snapshot="SOLICITANTE",
        status_conta_snapshot="ATIVA",
        ip_origem="127.0.0.1",
        user_agent="pytest",
        acao="TESTE_APPEND_ONLY",
        recurso_tipo="SISTEMA",
        decisao=DecisaoAuditoria.PERMITIDO,
    )

    with pytest.raises(DBAPIError, match="append-only"):
        await postgis_session.execute(
            text("UPDATE logs_auditoria SET acao = 'ADULTERADO' WHERE id = :id"),
            {"id": log.id},
        )
    await postgis_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await postgis_session.execute(
            text("DELETE FROM logs_auditoria WHERE id = :id"),
            {"id": log.id},
        )
    await postgis_session.rollback()
