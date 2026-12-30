"""Serviço de armazenamento S3-compatível com segregação estrita de buckets (Zona 2)."""

import asyncio
import hashlib
import math
import struct
import zlib
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any
from uuid import UUID

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings, get_settings
from app.core.exceptions import (
    AcessoNegadoError,
    EntregaExpiradaError,
    RangeInvalidoError,
    RecursoNaoEncontradoError,
    StorageIndisponivelError,
)
from app.models.cena_stac import ClassificacaoCena


class BucketRole(StrEnum):
    """Papéis lógicos de buckets segregados na Zona 2."""

    QUARANTINE = "QUARANTINE"
    COG_ABERTA = "COG_ABERTA"
    COG_RESTRITA = "COG_RESTRITA"
    STAGING = "STAGING"


@dataclass
class _CredenciaisBucket:
    bucket_nome: str
    endpoint_url: str
    access_key: str
    secret_key: str
    region: str
    addressing_style: str


@dataclass
class _ObjetoMock:
    conteudo: bytes
    content_type: str
    metadata: dict[str, str] = field(default_factory=dict)


def _chunk_png(tipo: bytes, dados: bytes) -> bytes:
    comprimento = struct.pack(">I", len(dados))
    crc = struct.pack(">I", zlib.crc32(tipo + dados) & 0xFFFFFFFF)
    return comprimento + tipo + dados + crc


def gerar_png_sintetico(semente: str, largura: int = 64, altura: int = 64) -> bytes:
    """Gera imagem PNG RGB válida e determinística em Python puro (apenas DEV/mock)."""
    digest = hashlib.sha256(semente.encode("utf-8")).digest()
    r_base, g_base, b_base = digest[0], digest[1], digest[2]
    faixa_x = max(1, (digest[3] % 16) + 4)
    faixa_y = max(1, (digest[4] % 16) + 4)

    linhas = bytearray()
    for y in range(altura):
        linhas.append(0)  # filtro PNG None
        for x in range(largura):
            grad_x = (x * 160) // max(1, largura)
            grad_y = (y * 140) // max(1, altura)
            padrao = 36 if ((x // faixa_x) + (y // faixa_y)) % 2 == 0 else 0
            r = (r_base + grad_x + padrao) % 256
            g = (g_base + grad_y + padrao) % 256
            b = (b_base + ((grad_x + grad_y) // 2)) % 256
            linhas.extend((r, g, b))

    ihdr = struct.pack(">IIBBBBB", largura, altura, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(linhas), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk_png(b"IHDR", ihdr)
        + _chunk_png(b"IDAT", idat)
        + _chunk_png(b"IEND", b"")
    )


def resolver_nome_bucket(role: BucketRole, settings: Settings) -> str:
    """Resolve o nome físico do bucket configurado por variáveis de ambiente."""
    mapa = {
        BucketRole.QUARANTINE: (settings.S3_QUARANTINE_BUCKET_NAME or "").strip()
        or (settings.S3_BUCKET_QUARANTINE or "").strip(),
        BucketRole.COG_ABERTA: (settings.S3_COG_ABERTA_BUCKET_NAME or "").strip()
        or (settings.S3_BUCKET_COG_ABERTA or "").strip(),
        BucketRole.COG_RESTRITA: (settings.S3_COG_RESTRITA_BUCKET_NAME or "").strip()
        or (settings.S3_BUCKET_COG_RESTRITA or "").strip(),
        BucketRole.STAGING: (settings.S3_STAGING_BUCKET_NAME or "").strip()
        or (settings.S3_BUCKET_STAGING or "").strip(),
    }
    nome = mapa[role]
    if not nome:
        raise StorageIndisponivelError(
            "Nome do bucket S3 não configurado para o papel solicitado (fail-closed)."
        )
    return nome


def validar_segregacao_bucket(
    classificacao: str | ClassificacaoCena,
    bucket_nome: str,
    settings: Settings,
) -> BucketRole:
    """Valida fail-closed o casamento estrito entre classificação da cena e bucket COG."""
    classif_val = classificacao.value if hasattr(classificacao, "value") else str(classificacao)
    bucket_limpo = (bucket_nome or "").strip()
    bucket_aberta = resolver_nome_bucket(BucketRole.COG_ABERTA, settings)
    bucket_restrita = resolver_nome_bucket(BucketRole.COG_RESTRITA, settings)

    if bucket_aberta == bucket_restrita:
        raise AcessoNegadoError(
            "Configuração insegura (fail-closed): buckets cog-aberta e cog-restrita não podem compartilhar o mesmo nome.",
            codigo_erro="VIOLACAO_SEGREGACAO_BUCKET",
        )

    if classif_val == ClassificacaoCena.ABERTA.value:
        if bucket_limpo != bucket_aberta:
            raise AcessoNegadoError(
                "Violação de segregação de buckets: cena ABERTA deve residir exclusivamente no bucket cog-aberta.",
                codigo_erro="VIOLACAO_SEGREGACAO_BUCKET",
            )
        return BucketRole.COG_ABERTA

    if classif_val == ClassificacaoCena.RESTRITA.value:
        if bucket_limpo != bucket_restrita:
            raise AcessoNegadoError(
                "Violação de segregação de buckets: cena RESTRITA deve residir exclusivamente no bucket cog-restrita.",
                codigo_erro="VIOLACAO_SEGREGACAO_BUCKET",
            )
        return BucketRole.COG_RESTRITA

    raise AcessoNegadoError(
        f"Classificação de cena '{classif_val}' inválida na validação de bucket (fail-closed).",
        codigo_erro="VIOLACAO_SEGREGACAO_BUCKET",
    )


def _montar_regra_lifecycle_staging(ttl_horas: int) -> dict[str, Any]:
    dias = max(1, math.ceil(max(1, ttl_horas) / 24))
    return {
        "Rules": [
            {
                "ID": "cope-staging-deliveries-ttl",
                "Status": "Enabled",
                "Filter": {"Prefix": ""},
                "Expiration": {"Days": dias},
            }
        ]
    }


def _validar_metadado_expiracao_staging(metadata: dict[str, str], chave: str, *, usar_http_410: bool = False) -> None:
    expira_str = metadata.get("expira_em_utc") or metadata.get("expira-em-utc")
    erro_cls = EntregaExpiradaError if usar_http_410 else RecursoNaoEncontradoError
    if not expira_str:
        raise erro_cls("Entrega temporária sem metadado de validade (fail-closed).")
    try:
        expira_em = datetime.fromisoformat(expira_str.replace("Z", "+00:00"))
        if expira_em.tzinfo is None:
            expira_em = expira_em.replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise erro_cls("Entrega temporária com metadado de expiração inválido (fail-closed).") from exc

    if datetime.now(timezone.utc) >= expira_em:
        raise erro_cls(f"Entrega temporária expirada ({chave}). Solicite nova extração.")


def _verificar_expiracao_staging(metadata: dict[str, str], chave: str) -> None:
    _validar_metadado_expiracao_staging(metadata, chave, usar_http_410=False)


def _validar_pares_buckets_cog(role_origem: BucketRole, role_destino: BucketRole) -> None:
    permitidos = {BucketRole.COG_ABERTA, BucketRole.COG_RESTRITA}
    if role_origem not in permitidos or role_destino not in permitidos or role_origem == role_destino:
        raise AcessoNegadoError(
            "Movimentação permitida exclusivamente entre os buckets segregados cog-aberta e cog-restrita.",
            codigo_erro="VIOLACAO_SEGREGACAO_BUCKET",
        )


def _normalizar_chave(chave: str) -> str:
    chave_limpa = (chave or "").strip().lstrip("/")
    if not chave_limpa or ".." in chave_limpa.split("/"):
        raise AcessoNegadoError("Chave de objeto S3 inválida.", codigo_erro="CHAVE_STORAGE_INVALIDA")
    return chave_limpa


class StorageBackend(ABC):
    """Interface abstrata para o storage segregado da Zona 2."""

    @abstractmethod
    async def gravar_quarentena(
        self,
        chave: str,
        conteudo: bytes,
        sha256_hex: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Armazena payload bruto de upload na quarentena antes da sanitização."""

    @abstractmethod
    async def remover_quarentena(self, chave: str) -> None:
        """Remove objeto temporário da quarentena após validação."""

    @abstractmethod
    async def obter_bytes(self, role: BucketRole, chave: str) -> bytes:
        """Lê bytes do bucket indicado, respeitando TTL em staging-deliveries."""

    @abstractmethod
    async def gravar_staging(
        self,
        chave: str,
        conteudo: bytes,
        *,
        pedido_id: UUID,
        destinatario_id: UUID,
        ttl_horas: int | None = None,
        content_type: str = "image/tiff",
    ) -> datetime:
        """Grava entrega temporária em staging-deliveries com TTL obrigatório."""

    @abstractmethod
    async def gerar_url_presignada_interna(
        self,
        role: BucketRole,
        chave: str,
        ttl_segundos: int | None = None,
    ) -> str:
        """Gera URL pré-assinada curta exclusivamente para consumo interno do proxy TiTiler."""

    @abstractmethod
    async def aplicar_politica_lifecycle_staging(
        self,
        ttl_horas: int | None = None,
    ) -> dict[str, Any]:
        """Configura política de expiração (TTL) no bucket staging-deliveries."""

    @abstractmethod
    async def verificar_saude(self) -> dict[str, Any]:
        """Retorna diagnóstico sanitizado do storage (sem endpoint ou credenciais)."""

    @abstractmethod
    async def mover_objeto_cog(
        self,
        *,
        role_origem: BucketRole,
        role_destino: BucketRole,
        chave: str,
    ) -> None:
        """Move objeto entre cog-aberta e cog-restrita (cópia + confirmação + remoção)."""

    @abstractmethod
    async def obter_intervalo_bytes_staging(
        self,
        chave: str,
        *,
        inicio: int | None = None,
        fim: int | None = None,
    ) -> tuple[bytes, int]:
        """Lê bytes (completos ou intervalo inclusivo) de staging-deliveries validando TTL (410)."""

    async def obter_tamanho_staging(self, chave: str) -> int:
        """Obtém tamanho total em bytes em staging-deliveries validando TTL (410)."""
        _, total = await self.obter_intervalo_bytes_staging(chave, inicio=None, fim=None)
        return total

    async def abrir_stream_staging(
        self,
        chave: str,
        *,
        inicio: int | None = None,
        fim: int | None = None,
        chunk_bytes: int = 65536,
    ) -> AsyncIterator[bytes]:
        """Retorna stream em chunks de staging-deliveries validando TTL (410)."""
        conteudo, _ = await self.obter_intervalo_bytes_staging(
            chave, inicio=inicio, fim=fim
        )

        async def _iter() -> AsyncIterator[bytes]:
            for pos in range(0, len(conteudo), chunk_bytes):
                yield conteudo[pos : pos + chunk_bytes]

        return _iter()


class Boto3S3StorageBackend(StorageBackend):
    """Adaptador S3-compatível real (Railway Storage Buckets na nuvem e SeaweedFS local/on-premises)."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._clients: dict[BucketRole, Any] = {}

    def _resolver_credenciais(self, role: BucketRole) -> _CredenciaisBucket:
        prefixo = {
            BucketRole.QUARANTINE: "S3_QUARANTINE",
            BucketRole.COG_ABERTA: "S3_COG_ABERTA",
            BucketRole.COG_RESTRITA: "S3_COG_RESTRITA",
            BucketRole.STAGING: "S3_STAGING",
        }[role]
        bucket_nome = resolver_nome_bucket(role, self._settings)
        endpoint = (getattr(self._settings, f"{prefixo}_ENDPOINT_URL", "") or "").strip() or (
            self._settings.S3_ENDPOINT_URL or ""
        ).strip()
        access_key = (getattr(self._settings, f"{prefixo}_ACCESS_KEY", "") or "").strip() or (
            self._settings.S3_ACCESS_KEY or ""
        ).strip()
        secret_key = (getattr(self._settings, f"{prefixo}_SECRET_KEY", "") or "").strip() or (
            self._settings.S3_SECRET_KEY or ""
        ).strip()
        region = (getattr(self._settings, f"{prefixo}_REGION", "") or "").strip() or (
            self._settings.S3_REGION or ""
        ).strip()
        addressing_style = (
            (getattr(self._settings, f"{prefixo}_ADDRESSING_STYLE", "") or "").strip()
            or (self._settings.S3_ADDRESSING_STYLE or "").strip()
        ).lower()

        if not bucket_nome or not endpoint or not access_key or not secret_key or not region:
            raise StorageIndisponivelError(
                "Credenciais do storage S3 não configuradas para o papel solicitado (fail-closed)."
            )
        if addressing_style not in {"path", "virtual"}:
            raise StorageIndisponivelError(
                "Estilo de endereçamento S3 inválido para o papel solicitado (fail-closed)."
            )

        return _CredenciaisBucket(
            bucket_nome=bucket_nome,
            endpoint_url=endpoint,
            access_key=access_key,
            secret_key=secret_key,
            region=region,
            addressing_style=addressing_style,
        )

    def _obter_client(self, role: BucketRole) -> tuple[Any, str]:
        cred = self._resolver_credenciais(role)
        if role not in self._clients:
            boto_cfg = BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": cred.addressing_style},
                connect_timeout=3,
                read_timeout=10,
                retries={"max_attempts": 2, "mode": "standard"},
            )
            self._clients[role] = boto3.client(
                "s3",
                endpoint_url=cred.endpoint_url,
                aws_access_key_id=cred.access_key,
                aws_secret_access_key=cred.secret_key,
                region_name=cred.region,
                config=boto_cfg,
            )
        return self._clients[role], cred.bucket_nome

    @staticmethod
    def _eh_erro_nao_encontrado(exc: ClientError) -> bool:
        codigo = str(exc.response.get("Error", {}).get("Code", ""))
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        return codigo in {"404", "NoSuchKey", "NotFound"} or status == 404

    async def gravar_quarentena(
        self,
        chave: str,
        conteudo: bytes,
        sha256_hex: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        chave_norm = _normalizar_chave(chave)

        def _put() -> None:
            client, bucket = self._obter_client(BucketRole.QUARANTINE)
            client.put_object(
                Bucket=bucket,
                Key=chave_norm,
                Body=conteudo,
                ContentType=content_type,
                Metadata={"sha256": sha256_hex, "origem": "upload-aoi"},
            )

        try:
            await asyncio.to_thread(_put)
        except (BotoCoreError, ClientError) as exc:
            raise StorageIndisponivelError(
                "Falha ao armazenar arquivo temporário na quarentena."
            ) from exc
        return chave_norm

    async def remover_quarentena(self, chave: str) -> None:
        chave_norm = _normalizar_chave(chave)

        def _delete() -> None:
            client, bucket = self._obter_client(BucketRole.QUARANTINE)
            client.delete_object(Bucket=bucket, Key=chave_norm)

        try:
            await asyncio.to_thread(_delete)
        except (BotoCoreError, ClientError) as exc:
            raise StorageIndisponivelError(
                "Falha ao remover objeto temporário da quarentena."
            ) from exc

    async def obter_bytes(self, role: BucketRole, chave: str) -> bytes:
        chave_norm = _normalizar_chave(chave)

        def _get() -> bytes:
            client, bucket = self._obter_client(role)
            if role == BucketRole.STAGING:
                head = client.head_object(Bucket=bucket, Key=chave_norm)
                _verificar_expiracao_staging(head.get("Metadata", {}), chave_norm)
            resp = client.get_object(Bucket=bucket, Key=chave_norm)
            return resp["Body"].read()

        try:
            return await asyncio.to_thread(_get)
        except RecursoNaoEncontradoError:
            raise
        except ClientError as exc:
            if self._eh_erro_nao_encontrado(exc):
                raise RecursoNaoEncontradoError("Objeto solicitado não encontrado no storage.") from exc
            raise StorageIndisponivelError("Falha ao ler objeto do storage segregado.") from exc
        except BotoCoreError as exc:
            raise StorageIndisponivelError("Storage S3 inacessível para leitura.") from exc

    async def gravar_staging(
        self,
        chave: str,
        conteudo: bytes,
        *,
        pedido_id: UUID,
        destinatario_id: UUID,
        ttl_horas: int | None = None,
        content_type: str = "image/tiff",
    ) -> datetime:
        chave_norm = _normalizar_chave(chave)
        ttl = ttl_horas if ttl_horas is not None else self._settings.STAGING_TTL_HOURS
        expira_em = datetime.now(timezone.utc) + timedelta(hours=max(1, ttl))

        def _put() -> None:
            client, bucket = self._obter_client(BucketRole.STAGING)
            client.put_object(
                Bucket=bucket,
                Key=chave_norm,
                Body=conteudo,
                ContentType=content_type,
                Metadata={
                    "pedido_id": str(pedido_id),
                    "destinatario_id": str(destinatario_id),
                    "ttl_horas": str(max(1, ttl)),
                    "expira_em_utc": expira_em.isoformat(),
                },
            )

        try:
            await asyncio.to_thread(_put)
        except (BotoCoreError, ClientError) as exc:
            raise StorageIndisponivelError(
                "Falha ao gravar entrega temporária em staging-deliveries."
            ) from exc
        return expira_em

    async def gerar_url_presignada_interna(
        self,
        role: BucketRole,
        chave: str,
        ttl_segundos: int | None = None,
    ) -> str:
        if role == BucketRole.QUARANTINE:
            raise AcessoNegadoError(
                "Geração de URL pré-assinada é proibida para o bucket de quarentena (fail-closed).",
                codigo_erro="VIOLACAO_SEGREGACAO_BUCKET",
            )
        chave_norm = _normalizar_chave(chave)
        ttl = ttl_segundos if ttl_segundos is not None else self._settings.S3_PRESIGNED_TTL_SECONDS
        ttl = max(1, min(int(ttl), 300))

        def _presign() -> str:
            client, bucket = self._obter_client(role)
            if role == BucketRole.STAGING:
                head = client.head_object(Bucket=bucket, Key=chave_norm)
                _verificar_expiracao_staging(head.get("Metadata", {}), chave_norm)
            return client.generate_presigned_url(
                ClientMethod="get_object",
                Params={"Bucket": bucket, "Key": chave_norm},
                ExpiresIn=ttl,
            )

        try:
            return await asyncio.to_thread(_presign)
        except RecursoNaoEncontradoError:
            raise
        except ClientError as exc:
            if self._eh_erro_nao_encontrado(exc):
                raise RecursoNaoEncontradoError("Objeto não encontrado para assinatura interna.") from exc
            raise StorageIndisponivelError("Falha ao assinar acesso interno ao objeto COG.") from exc
        except BotoCoreError as exc:
            raise StorageIndisponivelError("Storage S3 indisponível para assinatura interna.") from exc

    async def aplicar_politica_lifecycle_staging(
        self,
        ttl_horas: int | None = None,
    ) -> dict[str, Any]:
        ttl = ttl_horas if ttl_horas is not None else self._settings.STAGING_TTL_HOURS
        config_lifecycle = _montar_regra_lifecycle_staging(ttl)

        def _put_lifecycle() -> None:
            client, bucket = self._obter_client(BucketRole.STAGING)
            client.put_bucket_lifecycle_configuration(
                Bucket=bucket,
                LifecycleConfiguration=config_lifecycle,
            )

        try:
            await asyncio.to_thread(_put_lifecycle)
        except (BotoCoreError, ClientError) as exc:
            raise StorageIndisponivelError(
                "Falha ao aplicar política de expiração (TTL) no bucket staging-deliveries."
            ) from exc
        return config_lifecycle

    async def verificar_saude(self) -> dict[str, Any]:
        buckets_status: dict[str, bool] = {}
        disponivel = True
        for role in BucketRole:
            bucket_nome = resolver_nome_bucket(role, self._settings)
            try:
                cred = self._resolver_credenciais(role)
                buckets_status[bucket_nome] = bool(cred.endpoint_url and cred.access_key and cred.secret_key)
                if not buckets_status[bucket_nome]:
                    disponivel = False
            except StorageIndisponivelError:
                buckets_status[bucket_nome] = False
                disponivel = False

        return {
            "modo": "s3",
            "disponivel": disponivel,
            "buckets": buckets_status,
        }

    async def mover_objeto_cog(
        self,
        *,
        role_origem: BucketRole,
        role_destino: BucketRole,
        chave: str,
    ) -> None:
        _validar_pares_buckets_cog(role_origem, role_destino)
        chave_norm = _normalizar_chave(chave)

        def _move() -> None:
            client_origem, bucket_origem = self._obter_client(role_origem)
            client_destino, bucket_destino = self._obter_client(role_destino)
            try:
                resp_origem = client_origem.get_object(Bucket=bucket_origem, Key=chave_norm)
                corpo_origem = resp_origem["Body"].read()
            except ClientError as exc:
                if self._eh_erro_nao_encontrado(exc):
                    raise RecursoNaoEncontradoError("Objeto COG não encontrado no bucket de origem.") from exc
                raise StorageIndisponivelError(
                    "Falha ao ler objeto no bucket COG de origem durante reclassificação."
                ) from exc

            sha256_origem = hashlib.sha256(corpo_origem).hexdigest()
            content_type = resp_origem.get("ContentType") or "application/octet-stream"
            metadata = dict(resp_origem.get("Metadata") or {})

            client_destino.put_object(
                Bucket=bucket_destino,
                Key=chave_norm,
                Body=corpo_origem,
                ContentType=content_type,
                Metadata=metadata,
            )

            resp_destino = client_destino.get_object(Bucket=bucket_destino, Key=chave_norm)
            corpo_destino = resp_destino["Body"].read()
            sha256_destino = hashlib.sha256(corpo_destino).hexdigest()
            if sha256_destino != sha256_origem:
                try:
                    client_destino.delete_object(Bucket=bucket_destino, Key=chave_norm)
                except (BotoCoreError, ClientError):
                    pass
                raise StorageIndisponivelError(
                    "Integridade SHA-256 divergente ao mover objeto entre buckets COG (origem preservada)."
                )

            client_origem.delete_object(Bucket=bucket_origem, Key=chave_norm)

        try:
            await asyncio.to_thread(_move)
        except (RecursoNaoEncontradoError, StorageIndisponivelError):
            raise
        except ClientError as exc:
            raise StorageIndisponivelError(
                "Falha ao mover objeto entre os buckets segregados COG."
            ) from exc
        except BotoCoreError as exc:
            raise StorageIndisponivelError(
                "Storage S3 inacessível para reclassificação física do objeto."
            ) from exc

    async def obter_intervalo_bytes_staging(
        self,
        chave: str,
        *,
        inicio: int | None = None,
        fim: int | None = None,
    ) -> tuple[bytes, int]:
        chave_norm = _normalizar_chave(chave)

        def _get_range() -> tuple[bytes, int]:
            client, bucket = self._obter_client(BucketRole.STAGING)
            head = client.head_object(Bucket=bucket, Key=chave_norm)
            _validar_metadado_expiracao_staging(head.get("Metadata", {}), chave_norm, usar_http_410=True)
            total = int(head.get("ContentLength", 0))

            if inicio is None and fim is None:
                resp = client.get_object(Bucket=bucket, Key=chave_norm)
                conteudo = resp["Body"].read()
                return conteudo, len(conteudo) if total <= 0 else total

            if inicio is None or fim is None or total <= 0 or inicio < 0 or fim < inicio or fim >= total:
                raise RangeInvalidoError(total_bytes=max(0, total))

            resp = client.get_object(Bucket=bucket, Key=chave_norm, Range=f"bytes={inicio}-{fim}")
            return resp["Body"].read(), total

        try:
            return await asyncio.to_thread(_get_range)
        except (EntregaExpiradaError, RangeInvalidoError, RecursoNaoEncontradoError):
            raise
        except ClientError as exc:
            if self._eh_erro_nao_encontrado(exc):
                raise RecursoNaoEncontradoError("Entrega temporária não encontrada em staging.") from exc
            raise StorageIndisponivelError("Falha ao ler entrega temporária em staging.") from exc
        except BotoCoreError as exc:
            raise StorageIndisponivelError("Storage S3 inacessível para leitura de staging.") from exc

    async def obter_tamanho_staging(self, chave: str) -> int:
        chave_norm = _normalizar_chave(chave)

        def _head() -> int:
            client, bucket = self._obter_client(BucketRole.STAGING)
            head = client.head_object(Bucket=bucket, Key=chave_norm)
            _validar_metadado_expiracao_staging(head.get("Metadata", {}), chave_norm, usar_http_410=True)
            return int(head.get("ContentLength", 0))

        try:
            return await asyncio.to_thread(_head)
        except (EntregaExpiradaError, RangeInvalidoError, RecursoNaoEncontradoError):
            raise
        except ClientError as exc:
            if self._eh_erro_nao_encontrado(exc):
                raise RecursoNaoEncontradoError("Entrega temporária não encontrada em staging.") from exc
            raise StorageIndisponivelError("Falha ao consultar entrega temporária em staging.") from exc
        except BotoCoreError as exc:
            raise StorageIndisponivelError("Storage S3 inacessível para consulta de staging.") from exc

    async def abrir_stream_staging(
        self,
        chave: str,
        *,
        inicio: int | None = None,
        fim: int | None = None,
        chunk_bytes: int = 65536,
    ) -> AsyncIterator[bytes]:
        chave_norm = _normalizar_chave(chave)

        def _abrir() -> Any:
            client, bucket = self._obter_client(BucketRole.STAGING)
            head = client.head_object(Bucket=bucket, Key=chave_norm)
            _validar_metadado_expiracao_staging(head.get("Metadata", {}), chave_norm, usar_http_410=True)
            total = int(head.get("ContentLength", 0))

            if inicio is None and fim is None:
                resp = client.get_object(Bucket=bucket, Key=chave_norm)
                return resp["Body"]

            if inicio is None or fim is None or total <= 0 or inicio < 0 or fim < inicio or fim >= total:
                raise RangeInvalidoError(total_bytes=max(0, total))

            resp = client.get_object(Bucket=bucket, Key=chave_norm, Range=f"bytes={inicio}-{fim}")
            return resp["Body"]

        try:
            body = await asyncio.to_thread(_abrir)
        except (EntregaExpiradaError, RangeInvalidoError, RecursoNaoEncontradoError):
            raise
        except ClientError as exc:
            if self._eh_erro_nao_encontrado(exc):
                raise RecursoNaoEncontradoError("Entrega temporária não encontrada em staging.") from exc
            raise StorageIndisponivelError("Falha ao ler entrega temporária em staging.") from exc
        except BotoCoreError as exc:
            raise StorageIndisponivelError("Storage S3 inacessível para leitura de staging.") from exc

        async def _stream() -> AsyncIterator[bytes]:
            try:
                while True:
                    bloco = await asyncio.to_thread(body.read, chunk_bytes)
                    if not bloco:
                        break
                    yield bloco
            finally:
                await asyncio.to_thread(body.close)

        return _stream()


class MockS3StorageBackend(StorageBackend):
    """Storage sintético em memória para DEV/testes (bloqueado em APP_ENV=production)."""

    def __init__(self, settings: Settings) -> None:
        if settings.APP_ENV.strip().lower() in {"production", "prod"}:
            raise StorageIndisponivelError(
                "MockS3StorageBackend é proibido em ambiente de produção (fail-closed)."
            )
        self._settings = settings
        self._buckets: dict[BucketRole, dict[str, _ObjetoMock]] = {
            role: {} for role in BucketRole
        }
        self._politica_staging: dict[str, Any] = _montar_regra_lifecycle_staging(
            settings.STAGING_TTL_HOURS
        )
        self._popular_ativos_sinteticos()

    def _popular_ativos_sinteticos(self) -> None:
        cenas_abertas = [
            ("optico/2026/11/sintetico_br_df_001.cog.tif", "thumbs/sintetico_br_df_001.png"),
            ("sar/2026/11/sintetico_br_am_002.cog.tif", "thumbs/sintetico_br_am_002.png"),
        ]
        cenas_restritas = [
            ("sar/2026/11/sintetico_br_fn_r01.cog.tif", "thumbs/restrita/sintetico_br_fn_r01.png"),
            ("msi/2026/11/sintetico_br_as_r02.cog.tif", "thumbs/restrita/sintetico_br_as_r02.png"),
        ]
        for cog_key, thumb_key in cenas_abertas:
            self._buckets[BucketRole.COG_ABERTA][cog_key] = _ObjetoMock(
                conteudo=b"II*\x00COG-SINTETICO-ABERTA",
                content_type="image/tiff",
            )
            self._buckets[BucketRole.COG_ABERTA][thumb_key] = _ObjetoMock(
                conteudo=gerar_png_sintetico(f"aberta:{thumb_key}", largura=64, altura=64),
                content_type="image/png",
            )
        for cog_key, thumb_key in cenas_restritas:
            self._buckets[BucketRole.COG_RESTRITA][cog_key] = _ObjetoMock(
                conteudo=b"II*\x00COG-SINTETICO-RESTRITA",
                content_type="image/tiff",
            )
            self._buckets[BucketRole.COG_RESTRITA][thumb_key] = _ObjetoMock(
                conteudo=gerar_png_sintetico(f"restrita:{thumb_key}", largura=64, altura=64),
                content_type="image/png",
            )

    def definir_metadata_mock(self, role: BucketRole, chave: str, metadata: dict[str, str]) -> None:
        """Utilitário exclusivo para testes simularem expiração de TTL em staging."""
        chave_norm = _normalizar_chave(chave)
        objeto = self._buckets[role].get(chave_norm)
        if objeto is None:
            raise RecursoNaoEncontradoError("Objeto mock não encontrado.")
        objeto.metadata.update(metadata)

    def existe_objeto(self, role: BucketRole, chave: str) -> bool:
        return _normalizar_chave(chave) in self._buckets[role]

    def registrar_cog_mock(
        self,
        role: BucketRole,
        chave: str,
        conteudo: bytes | None = None,
    ) -> str:
        """Registra ativo COG sintético em memória após conclusão de ingestão."""
        if role not in {BucketRole.COG_ABERTA, BucketRole.COG_RESTRITA}:
            raise AcessoNegadoError(
                "Apenas buckets COG segregados podem receber ativos catalogados.",
                codigo_erro="VIOLACAO_SEGREGACAO_BUCKET",
            )
        chave_norm = _normalizar_chave(chave)
        self._buckets[role][chave_norm] = _ObjetoMock(
            conteudo=conteudo or b"II*\x00COG-SINTETICO-INGERIDO",
            content_type="image/tiff",
        )
        return chave_norm

    async def gravar_quarentena(
        self,
        chave: str,
        conteudo: bytes,
        sha256_hex: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        chave_norm = _normalizar_chave(chave)
        self._buckets[BucketRole.QUARANTINE][chave_norm] = _ObjetoMock(
            conteudo=conteudo,
            content_type=content_type,
            metadata={"sha256": sha256_hex, "origem": "upload-aoi"},
        )
        return chave_norm

    async def remover_quarentena(self, chave: str) -> None:
        chave_norm = _normalizar_chave(chave)
        self._buckets[BucketRole.QUARANTINE].pop(chave_norm, None)

    async def obter_bytes(self, role: BucketRole, chave: str) -> bytes:
        chave_norm = _normalizar_chave(chave)
        objeto = self._buckets[role].get(chave_norm)
        if objeto is None:
            raise RecursoNaoEncontradoError("Objeto solicitado não encontrado no storage.")
        if role == BucketRole.STAGING:
            _verificar_expiracao_staging(objeto.metadata, chave_norm)
        return objeto.conteudo

    async def gravar_staging(
        self,
        chave: str,
        conteudo: bytes,
        *,
        pedido_id: UUID,
        destinatario_id: UUID,
        ttl_horas: int | None = None,
        content_type: str = "image/tiff",
    ) -> datetime:
        chave_norm = _normalizar_chave(chave)
        ttl = ttl_horas if ttl_horas is not None else self._settings.STAGING_TTL_HOURS
        expira_em = datetime.now(timezone.utc) + timedelta(hours=max(1, ttl))
        self._buckets[BucketRole.STAGING][chave_norm] = _ObjetoMock(
            conteudo=conteudo,
            content_type=content_type,
            metadata={
                "pedido_id": str(pedido_id),
                "destinatario_id": str(destinatario_id),
                "ttl_horas": str(max(1, ttl)),
                "expira_em_utc": expira_em.isoformat(),
            },
        )
        return expira_em

    async def gerar_url_presignada_interna(
        self,
        role: BucketRole,
        chave: str,
        ttl_segundos: int | None = None,
    ) -> str:
        if role == BucketRole.QUARANTINE:
            raise AcessoNegadoError(
                "Geração de URL pré-assinada é proibida para o bucket de quarentena (fail-closed).",
                codigo_erro="VIOLACAO_SEGREGACAO_BUCKET",
            )
        chave_norm = _normalizar_chave(chave)
        objeto = self._buckets[role].get(chave_norm)
        if objeto is None:
            raise RecursoNaoEncontradoError("Objeto não encontrado para assinatura interna.")
        if role == BucketRole.STAGING:
            _verificar_expiracao_staging(objeto.metadata, chave_norm)
        ttl = ttl_segundos if ttl_segundos is not None else self._settings.S3_PRESIGNED_TTL_SECONDS
        ttl = max(1, min(int(ttl), 300))
        bucket_nome = resolver_nome_bucket(role, self._settings)
        assinatura = hashlib.sha256(f"mock|{bucket_nome}|{chave_norm}|{ttl}".encode("utf-8")).hexdigest()[:16]
        return f"mock-s3://{bucket_nome}/{chave_norm}?X-Mock-Expires={ttl}&X-Mock-Sig={assinatura}"

    async def aplicar_politica_lifecycle_staging(
        self,
        ttl_horas: int | None = None,
    ) -> dict[str, Any]:
        ttl = ttl_horas if ttl_horas is not None else self._settings.STAGING_TTL_HOURS
        self._politica_staging = _montar_regra_lifecycle_staging(ttl)
        return self._politica_staging

    async def verificar_saude(self) -> dict[str, Any]:
        return {
            "modo": "mock",
            "disponivel": True,
            "buckets": {resolver_nome_bucket(role, self._settings): True for role in BucketRole},
        }

    async def mover_objeto_cog(
        self,
        *,
        role_origem: BucketRole,
        role_destino: BucketRole,
        chave: str,
    ) -> None:
        _validar_pares_buckets_cog(role_origem, role_destino)
        chave_norm = _normalizar_chave(chave)
        objeto = self._buckets[role_origem].get(chave_norm)
        if objeto is None:
            raise RecursoNaoEncontradoError("Objeto COG não encontrado no bucket de origem.")
        copia = _ObjetoMock(
            conteudo=objeto.conteudo,
            content_type=objeto.content_type,
            metadata=dict(objeto.metadata),
        )
        self._buckets[role_destino][chave_norm] = copia
        self._buckets[role_origem].pop(chave_norm, None)

    async def obter_intervalo_bytes_staging(
        self,
        chave: str,
        *,
        inicio: int | None = None,
        fim: int | None = None,
    ) -> tuple[bytes, int]:
        chave_norm = _normalizar_chave(chave)
        objeto = self._buckets[BucketRole.STAGING].get(chave_norm)
        if objeto is None:
            raise RecursoNaoEncontradoError("Entrega temporária não encontrada em staging.")
        _validar_metadado_expiracao_staging(objeto.metadata, chave_norm, usar_http_410=True)
        total = len(objeto.conteudo)

        if inicio is None and fim is None:
            return objeto.conteudo, total

        if inicio is None or fim is None or total <= 0 or inicio < 0 or fim < inicio or fim >= total:
            raise RangeInvalidoError(total_bytes=total)

        return objeto.conteudo[inicio : fim + 1], total


_mock_storage_instancia: MockS3StorageBackend | None = None


def reset_mock_storage() -> None:
    """Reinicia a instância em memória do storage mock (útil entre testes)."""
    global _mock_storage_instancia
    _mock_storage_instancia = None


def get_storage_service(settings: Settings | None = None) -> StorageBackend:
    """Fábrica do serviço de storage segregado conforme S3_STORAGE_MODE."""
    cfg = settings or get_settings()
    if cfg.S3_STORAGE_MODE == "s3":
        return Boto3S3StorageBackend(cfg)
    if cfg.S3_STORAGE_MODE == "mock":
        global _mock_storage_instancia
        if _mock_storage_instancia is None or _mock_storage_instancia._settings != cfg:
            _mock_storage_instancia = MockS3StorageBackend(cfg)
        return _mock_storage_instancia
    raise StorageIndisponivelError("Modo de storage S3 configurado é inválido (fail-closed).")
