"""Testes de segregação dos 4 buckets S3, TTL staging e travas fail-closed de produção."""

import io
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError

from app.core.config import Settings
from app.core.exceptions import (
    AcessoNegadoError,
    RecursoNaoEncontradoError,
    StorageIndisponivelError,
)
from app.models.cena_stac import ClassificacaoCena
from app.services.storage_service import (
    Boto3S3StorageBackend,
    BucketRole,
    MockS3StorageBackend,
    validar_segregacao_bucket,
)


def _settings_dev(**overrides) -> Settings:
    base = dict(
        APP_ENV="test",
        S3_STORAGE_MODE="mock",
        S3_ENDPOINT_URL="https://s3-interno.exemplo.local",
        S3_ACCESS_KEY="chave-teste",
        S3_SECRET_KEY="segredo-teste",
        S3_BUCKET_QUARANTINE="quarantine",
        S3_BUCKET_COG_ABERTA="cog-aberta",
        S3_BUCKET_COG_RESTRITA="cog-restrita",
        S3_BUCKET_STAGING="staging-deliveries",
        STAGING_TTL_HOURS=48,
        TITILER_MODE="mock",
    )
    base.update(overrides)
    return Settings(**base)


def test_validacao_segregacao_buckets_bloqueia_cruzamento() -> None:
    cfg = _settings_dev()
    assert validar_segregacao_bucket(ClassificacaoCena.ABERTA, "cog-aberta", cfg) == BucketRole.COG_ABERTA
    assert validar_segregacao_bucket(ClassificacaoCena.RESTRITA, "cog-restrita", cfg) == BucketRole.COG_RESTRITA

    with pytest.raises(AcessoNegadoError) as exc_1:
        validar_segregacao_bucket(ClassificacaoCena.RESTRITA, "cog-aberta", cfg)
    assert exc_1.value.codigo_erro == "VIOLACAO_SEGREGACAO_BUCKET"

    with pytest.raises(AcessoNegadoError) as exc_2:
        validar_segregacao_bucket(ClassificacaoCena.ABERTA, "cog-restrita", cfg)
    assert exc_2.value.codigo_erro == "VIOLACAO_SEGREGACAO_BUCKET"

    with pytest.raises(AcessoNegadoError):
        validar_segregacao_bucket("SECRETA", "cog-restrita", cfg)


async def test_mock_storage_segregacao_quarentena_staging_ttl_e_saude() -> None:
    cfg = _settings_dev()
    storage = MockS3StorageBackend(cfg)

    # Ativos PNG sintéticos pré-carregados
    png_aberta = await storage.obter_bytes(BucketRole.COG_ABERTA, "thumbs/sintetico_br_df_001.png")
    png_restrita = await storage.obter_bytes(BucketRole.COG_RESTRITA, "thumbs/restrita/sintetico_br_fn_r01.png")
    assert png_aberta.startswith(b"\x89PNG\r\n\x1a\n")
    assert png_restrita.startswith(b"\x89PNG\r\n\x1a\n")

    # Segregação física lógica: objeto restrito não existe no bucket aberto
    with pytest.raises(RecursoNaoEncontradoError):
        await storage.obter_bytes(BucketRole.COG_ABERTA, "thumbs/restrita/sintetico_br_fn_r01.png")

    # Quarentena: nunca emite presigned URL
    chave_q = await storage.gravar_quarentena("quarentena/teste.bin", b"abc", sha256_hex="0" * 64)
    assert storage.existe_objeto(BucketRole.QUARANTINE, chave_q)
    with pytest.raises(AcessoNegadoError):
        await storage.gerar_url_presignada_interna(BucketRole.QUARANTINE, chave_q)
    await storage.remover_quarentena(chave_q)
    assert not storage.existe_objeto(BucketRole.QUARANTINE, chave_q)

    # Staging com TTL: leitura válida antes da expiração e bloqueada após expiração
    expira_em = await storage.gravar_staging(
        "entregas/p1/produto.tif",
        b"conteudo-staging",
        pedido_id=uuid4(),
        destinatario_id=uuid4(),
        ttl_horas=48,
    )
    assert expira_em > datetime.now(timezone.utc)
    assert await storage.obter_bytes(BucketRole.STAGING, "entregas/p1/produto.tif") == b"conteudo-staging"

    passado = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    storage.definir_metadata_mock(BucketRole.STAGING, "entregas/p1/produto.tif", {"expira_em_utc": passado})
    with pytest.raises(RecursoNaoEncontradoError, match="expirada"):
        await storage.obter_bytes(BucketRole.STAGING, "entregas/p1/produto.tif")

    # Política lifecycle staging
    lifecycle = await storage.aplicar_politica_lifecycle_staging(ttl_horas=48)
    assert lifecycle["Rules"][0]["Expiration"]["Days"] == 2

    # Saúde sanitizada: nunca expõe endpoint ou segredos
    saude = await storage.verificar_saude()
    assert saude["disponivel"] is True
    assert set(saude["buckets"].keys()) == {"quarantine", "cog-aberta", "cog-restrita", "staging-deliveries"}
    assert "s3-interno.exemplo.local" not in str(saude)
    assert "segredo-teste" not in str(saude)


class _StubS3Client:
    def __init__(self) -> None:
        self.chamadas: list[tuple[str, dict]] = []
        self.objetos: dict[tuple[str, str], dict] = {}

    def put_object(self, **kwargs):
        self.chamadas.append(("put_object", kwargs))
        self.objetos[(kwargs["Bucket"], kwargs["Key"])] = {
            "Body": kwargs["Body"],
            "Metadata": kwargs.get("Metadata", {}),
        }

    def delete_object(self, **kwargs):
        self.chamadas.append(("delete_object", kwargs))
        self.objetos.pop((kwargs["Bucket"], kwargs["Key"]), None)

    def head_object(self, **kwargs):
        self.chamadas.append(("head_object", kwargs))
        obj = self.objetos.get((kwargs["Bucket"], kwargs["Key"]))
        if obj is None:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        return {"Metadata": obj["Metadata"]}

    def get_object(self, **kwargs):
        self.chamadas.append(("get_object", kwargs))
        obj = self.objetos.get((kwargs["Bucket"], kwargs["Key"]))
        if obj is None:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "Missing"}}, "GetObject")
        return {"Body": io.BytesIO(obj["Body"])}

    def generate_presigned_url(self, ClientMethod, Params, ExpiresIn):
        self.chamadas.append(("generate_presigned_url", {"Params": Params, "ExpiresIn": ExpiresIn}))
        return f"https://presigned.local/{Params['Bucket']}/{Params['Key']}?exp={ExpiresIn}"

    def put_bucket_lifecycle_configuration(self, **kwargs):
        self.chamadas.append(("put_bucket_lifecycle_configuration", kwargs))


async def test_boto3_storage_backend_stub_buckets_ttl_e_erros_sanitizados() -> None:
    cfg = _settings_dev(S3_STORAGE_MODE="s3", TITILER_MODE="proxy")
    backend = Boto3S3StorageBackend(cfg)
    stub = _StubS3Client()
    for role in BucketRole:
        backend._clients[role] = stub

    await backend.gravar_quarentena("q/a.bin", b"dados", sha256_hex="1" * 64)
    assert await backend.obter_bytes(BucketRole.QUARANTINE, "q/a.bin") == b"dados"
    await backend.remover_quarentena("q/a.bin")

    await backend.gravar_staging(
        "s/item.tif",
        b"tif",
        pedido_id=uuid4(),
        destinatario_id=uuid4(),
        ttl_horas=48,
    )
    url = await backend.gerar_url_presignada_interna(BucketRole.STAGING, "s/item.tif", ttl_segundos=60)
    assert "staging-deliveries/s/item.tif?exp=60" in url

    lifecycle = await backend.aplicar_politica_lifecycle_staging(48)
    assert lifecycle["Rules"][0]["Expiration"]["Days"] == 2

    with pytest.raises(RecursoNaoEncontradoError):
        await backend.obter_bytes(BucketRole.COG_ABERTA, "inexistente.cog.tif")

    # Sem credenciais configuradas: falha fechado sem vazar endpoint
    cfg_sem_cred = _settings_dev(S3_STORAGE_MODE="s3", S3_ACCESS_KEY="", S3_SECRET_KEY="")
    backend_sem_cred = Boto3S3StorageBackend(cfg_sem_cred)
    with pytest.raises(StorageIndisponivelError) as exc:
        await backend_sem_cred.obter_bytes(BucketRole.COG_ABERTA, "x.tif")
    assert "s3-interno.exemplo.local" not in exc.value.mensagem


def test_trava_fail_closed_bloqueia_mock_em_producao() -> None:
    with pytest.raises(ValueError, match="S3_STORAGE_MODE"):
        Settings(APP_ENV="production", S3_STORAGE_MODE="mock", TITILER_MODE="proxy")
    with pytest.raises(ValueError, match="TITILER_MODE"):
        Settings(APP_ENV="production", S3_STORAGE_MODE="s3", TITILER_MODE="mock")

    cfg_prod = Settings(APP_ENV="production", S3_STORAGE_MODE="s3", TITILER_MODE="proxy")
    with pytest.raises(StorageIndisponivelError):
        MockS3StorageBackend(cfg_prod)
