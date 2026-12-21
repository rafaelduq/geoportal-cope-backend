"""Conector mock determinístico para DEV/Railway (dados 100% sintéticos do Brasil)."""

import hashlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.services.connectors.base import (
    EntregaStagingTemporaria,
    JanelaPassagemSintetica,
    ReciboOrdemZona3,
    ResultadoGeracaoCOG,
    SpaceSystemConnector,
    StatusConectorOut,
    StatusOrdemZona3,
)


class MockOperationalConnector(SpaceSystemConnector):
    """Simulador determinístico dos servidores operacionais da Zona 3."""

    def __init__(
        self,
        *,
        staging_bucket_padrao: str = "staging-deliveries",
        staging_ttl_horas_padrao: int = 48,
    ) -> None:
        self._staging_bucket_padrao = staging_bucket_padrao
        self._staging_ttl_horas_padrao = staging_ttl_horas_padrao

    async def verificar_disponibilidade(self) -> StatusConectorOut:
        return StatusConectorOut(
            modo="mock",
            disponivel=True,
            detalhe="Conector sintético da Zona 3 ativo (dados simulados do Brasil).",
        )

    async def simular_viabilidade_coleta(
        self,
        *,
        sistema_codigo: str,
        geometria_geojson: dict[str, Any],
        janela_inicio: datetime,
        janela_fim: datetime,
        parametros: dict[str, Any] | None = None,
    ) -> list[JanelaPassagemSintetica]:
        inicio_utc = (
            janela_inicio if janela_inicio.tzinfo else janela_inicio.replace(tzinfo=timezone.utc)
        )
        fim_utc = janela_fim if janela_fim.tzinfo else janela_fim.replace(tzinfo=timezone.utc)
        if fim_utc <= inicio_utc:
            return []

        semente = hashlib.sha256(
            f"{sistema_codigo}|{geometria_geojson}|{inicio_utc.isoformat()}".encode("utf-8")
        ).hexdigest()
        offset_horas = int(semente[:2], 16) % 6 + 2
        passagem_1_inicio = inicio_utc + timedelta(hours=offset_horas)
        if passagem_1_inicio >= fim_utc:
            passagem_1_inicio = inicio_utc

        janelas = [
            JanelaPassagemSintetica(
                sistema_codigo=sistema_codigo,
                inicio_utc=passagem_1_inicio,
                fim_utc=min(passagem_1_inicio + timedelta(minutes=12), fim_utc),
                angulo_incidencia_graus=round(22.0 + (int(semente[2:4], 16) % 200) / 10.0, 1),
                probabilidade_nuvens_pct=None
                if "SAR" in sistema_codigo.upper()
                else round((int(semente[4:6], 16) % 60), 1),
                viavel=True,
            )
        ]

        passagem_2_inicio = passagem_1_inicio + timedelta(hours=24)
        if passagem_2_inicio < fim_utc:
            janelas.append(
                JanelaPassagemSintetica(
                    sistema_codigo=sistema_codigo,
                    inicio_utc=passagem_2_inicio,
                    fim_utc=min(passagem_2_inicio + timedelta(minutes=12), fim_utc),
                    angulo_incidencia_graus=round(28.0 + (int(semente[6:8], 16) % 150) / 10.0, 1),
                    probabilidade_nuvens_pct=None
                    if "SAR" in sistema_codigo.upper()
                    else round((int(semente[8:10], 16) % 45), 1),
                    viavel=True,
                )
            )
        return janelas

    async def submeter_pedido_zona3(
        self,
        *,
        protocolo: str,
        sistema_codigo: str,
        modalidade: str,
        payload: dict[str, Any],
    ) -> ReciboOrdemZona3:
        digest = hashlib.sha256(
            f"{protocolo}|{sistema_codigo}|{modalidade}".encode("utf-8")
        ).hexdigest()[:10].upper()
        return ReciboOrdemZona3(
            ordem_externa_id=f"Z3-MOCK-{digest}",
            protocolo=protocolo,
            status_stapi="accepted",
            mensagem=f"Ordem sintética registrada na Zona 3 para o sistema {sistema_codigo}.",
        )

    async def consultar_ordem_zona3(self, ordem_externa_id: str) -> StatusOrdemZona3:
        digest = hashlib.sha256(ordem_externa_id.encode("utf-8")).hexdigest()[:8].upper()
        return StatusOrdemZona3(
            ordem_externa_id=ordem_externa_id,
            status_stapi="processing",
            progresso_pct=65,
            referencia_bruta_zona3=f"zona3://bruto/sintetico/{digest}.safe",
        )

    async def solicitar_publicacao_cog_leve(
        self,
        *,
        referencia_bruta_zona3: str,
        bucket_destino: str,
    ) -> ResultadoGeracaoCOG:
        digest = hashlib.sha256(
            f"{referencia_bruta_zona3}|{bucket_destino}".encode("utf-8")
        ).hexdigest()
        return ResultadoGeracaoCOG(
            bucket_destino=bucket_destino,
            cog_key=f"sintetico/{digest[:16]}.cog.tif",
            file_checksum_sha256=digest,
            tamanho_estimado_mb=Decimal("184.50"),
        )

    async def buscar_produto_para_staging(
        self,
        *,
        referencia_bruta_zona3: str,
        pedido_id: UUID,
        destinatario_id: UUID,
        formato_produto: str = "GeoTIFF-Tecnico",
        recorte_geojson: dict[str, Any] | None = None,
        staging_bucket: str | None = None,
        ttl_horas: int | None = None,
    ) -> EntregaStagingTemporaria:
        bucket = staging_bucket or self._staging_bucket_padrao
        ttl = ttl_horas if ttl_horas is not None else self._staging_ttl_horas_padrao
        agora = datetime.now(timezone.utc)
        semente = f"{referencia_bruta_zona3}|{pedido_id}|{destinatario_id}|{formato_produto}|{recorte_geojson}"
        checksum = hashlib.sha256(semente.encode("utf-8")).hexdigest()
        extensao = "zip" if "SAFE" in formato_produto.upper() else "tif"
        return EntregaStagingTemporaria(
            referencia_bruta_zona3=referencia_bruta_zona3,
            pedido_id=pedido_id,
            destinatario_id=destinatario_id,
            staging_bucket=bucket,
            staging_key=f"entregas/{pedido_id}/{checksum[:16]}.{extensao}",
            formato_produto=formato_produto,
            checksum_sha256=checksum,
            tamanho_estimado_mb=Decimal("312.75" if recorte_geojson is None else "96.40"),
            ttl_horas=ttl,
            expira_em_utc=agora + timedelta(hours=ttl),
            dado_bruto_preservado_zona3=True,
        )
