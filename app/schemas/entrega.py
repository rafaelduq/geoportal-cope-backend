"""Schemas Pydantic do Motor de Entregas Otimizadas e Staging TTL (Etapa B4)."""

import re
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.job_entrega import (
    JobEntrega,
    ModoEntrega,
    PerfilEntrega,
    StatusJobEntrega,
)

PADRAO_DESTINO_SFTP = re.compile(r"^[A-Za-z0-9._/-]{3,128}$")


class EstimativaEntregaIn(BaseModel):
    """Parâmetros para simulação prévia de tamanho e economia de banda."""

    model_config = ConfigDict(extra="forbid")

    cena_stac_id: UUID
    perfil_entrega: PerfilEntrega = PerfilEntrega.OPERACIONAL_COG_16BIT
    modo_entrega: ModoEntrega = ModoEntrega.DOWNLOAD_COMPLETO
    polarizacoes_selecionadas: list[str] | None = None
    geometria_aoi: dict[str, Any] | None = None


class EstimativaEntregaOut(BaseModel):
    """Resultado do recálculo dinâmico de volume e economia de banda."""

    model_config = ConfigDict(extra="forbid")

    cena_stac_id: UUID
    perfil_entrega: PerfilEntrega
    modo_entrega: ModoEntrega
    polarizacoes_selecionadas: list[str]
    fator_polarizacoes: float
    fator_recorte_aoi: float
    tamanho_original_referencia_mb: Decimal
    tamanho_estimado_mb: Decimal
    economia_banda_pct: Decimal
    bbox_recorte: list[float] | None = None


class CriarJobEntregaIn(EstimativaEntregaIn):
    """Requisição para enfileirar preparo de entrega otimizada em staging-deliveries."""

    model_config = ConfigDict(extra="forbid")

    pedido_id: UUID | None = None
    destino_sftp_referencia: str | None = Field(
        default=None,
        description="Identificador lógico da caixa SFTP homologada (proibido URL/caminho relativo).",
    )

    @field_validator("destino_sftp_referencia")
    @classmethod
    def validar_destino_sftp(cls, valor: str | None) -> str | None:
        if valor is None:
            return None
        limpo = valor.strip()
        if not limpo:
            return None
        if "://" in limpo or ".." in limpo or not PADRAO_DESTINO_SFTP.match(limpo):
            raise ValueError(
                "Identificador SFTP inválido: informe apenas referência lógica homologada "
                "(letras, números, '.', '_', '-' ou '/', sem '://' ou '..')."
            )
        return limpo


class JobEntregaOut(BaseModel):
    """Representação sanitizada do job de entrega.

    Por construção, omite referencia_bruta_zona3, staging_bucket e URIs S3 internas.
    """

    model_config = ConfigDict(extra="forbid")

    id: UUID
    protocolo_entrega: str
    solicitante_id: UUID
    cena_stac_id: UUID
    pedido_id: UUID | None = None
    perfil_entrega: PerfilEntrega
    modo_entrega: ModoEntrega
    polarizacoes_selecionadas: list[str]
    bbox_aoi_recorte: list[float] | None = None
    status: StatusJobEntrega
    tamanho_original_referencia_mb: Decimal
    tamanho_estimado_mb: Decimal
    economia_banda_pct: Decimal
    tamanho_bytes: int | None = None
    sha256_pacote: str | None = None
    marca_dagua_rastreio_id: str
    expira_em_utc: datetime | None = None
    downloads_realizados: int
    destino_sftp_referencia: str | None = None
    mensagem_erro: str | None = None
    download_url: str | None = None
    criado_em: datetime
    concluido_em: datetime | None = None

    @classmethod
    def de_modelo(cls, job: JobEntrega) -> "JobEntregaOut":
        status_enum = StatusJobEntrega(job.status)
        return cls(
            id=job.id,
            protocolo_entrega=job.protocolo_entrega,
            solicitante_id=job.solicitante_id,
            cena_stac_id=job.cena_stac_id,
            pedido_id=job.pedido_id,
            perfil_entrega=PerfilEntrega(job.perfil_entrega),
            modo_entrega=ModoEntrega(job.modo_entrega),
            polarizacoes_selecionadas=list(job.polarizacoes_selecionadas or []),
            bbox_aoi_recorte=[float(c) for c in job.bbox_aoi_recorte]
            if job.bbox_aoi_recorte is not None
            else None,
            status=status_enum,
            tamanho_original_referencia_mb=job.tamanho_original_referencia_mb,
            tamanho_estimado_mb=job.tamanho_estimado_mb,
            economia_banda_pct=job.economia_banda_pct,
            tamanho_bytes=job.tamanho_bytes,
            sha256_pacote=job.sha256_pacote,
            marca_dagua_rastreio_id=job.marca_dagua_rastreio_id,
            expira_em_utc=job.expira_em_utc,
            downloads_realizados=int(job.downloads_realizados or 0),
            destino_sftp_referencia=job.destino_sftp_referencia,
            mensagem_erro=job.mensagem_erro,
            download_url=f"/api/v1/entregas/{job.id}/download"
            if status_enum == StatusJobEntrega.PRONTO
            else None,
            criado_em=job.criado_em,
            concluido_em=job.concluido_em,
        )


class ListaJobsEntregaPaginadaOut(BaseModel):
    """Envelope paginado da listagem /api/v1/entregas."""

    model_config = ConfigDict(extra="forbid")

    total: int
    limit: int
    offset: int
    itens: list[JobEntregaOut]
