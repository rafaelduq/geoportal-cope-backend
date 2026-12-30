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
            "ContentType": kwargs.get("ContentType", "application/octet-stream"),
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
        return {"Metadata": obj["Metadata"], "ContentLength": len(obj["Body"])}

    def get_object(self, **kwargs):
        self.chamadas.append(("get_object", kwargs))
        obj = self.objetos.get((kwargs["Bucket"], kwargs["Key"]))
        if obj is None:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "Missing"}}, "GetObject")
        return {
            "Body": io.BytesIO(obj["Body"]),
            "ContentType": obj.get("ContentType", "application/octet-stream"),
            "Metadata": dict(obj.get("Metadata", {})),
        }

    def copy_object(self, **kwargs):
        raise AssertionError("copy_object não deve ser usado entre buckets segregados")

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


def test_credenciais_independentes_por_papel_e_fallback_global(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_railway = _settings_dev(
        S3_STORAGE_MODE="s3",
        TITILER_MODE="proxy",
        S3_ENDPOINT_URL="",
        S3_ACCESS_KEY="",
        S3_SECRET_KEY="",
        S3_QUARANTINE_ENDPOINT_URL="https://quarantine.storage.railway.internal",
        S3_QUARANTINE_BUCKET_NAME="cope-quarantine-rw",
        S3_QUARANTINE_ACCESS_KEY="ak-q",
        S3_QUARANTINE_SECRET_KEY="sk-q",
        S3_QUARANTINE_REGION="auto",
        S3_QUARANTINE_ADDRESSING_STYLE="virtual",
        S3_COG_ABERTA_ENDPOINT_URL="https://aberta.storage.railway.internal",
        S3_COG_ABERTA_BUCKET_NAME="cope-aberta-rw",
        S3_COG_ABERTA_ACCESS_KEY="ak-a",
        S3_COG_ABERTA_SECRET_KEY="sk-a",
        S3_COG_ABERTA_REGION="us-west-2",
        S3_COG_ABERTA_ADDRESSING_STYLE="path",
        S3_COG_RESTRITA_ENDPOINT_URL="https://restrita.storage.railway.internal",
        S3_COG_RESTRITA_BUCKET_NAME="cope-restrita-rw",
        S3_COG_RESTRITA_ACCESS_KEY="ak-r",
        S3_COG_RESTRITA_SECRET_KEY="sk-r",
        S3_COG_RESTRITA_REGION="eu-central-1",
        S3_COG_RESTRITA_ADDRESSING_STYLE="virtual",
        S3_STAGING_ENDPOINT_URL="https://staging.storage.railway.internal",
        S3_STAGING_BUCKET_NAME="cope-staging-rw",
        S3_STAGING_ACCESS_KEY="ak-s",
        S3_STAGING_SECRET_KEY="sk-s",
        S3_STAGING_REGION="sa-east-1",
        S3_STAGING_ADDRESSING_STYLE="path",
    )
    criados: dict[str, dict] = {}

    def _fake_client(service_name, **kwargs):
        assert service_name == "s3"
        criados[kwargs["endpoint_url"]] = kwargs
        return _StubS3Client()

    monkeypatch.setattr("app.services.storage_service.boto3.client", _fake_client)
    backend = Boto3S3StorageBackend(cfg_railway)

    esperados = {
        BucketRole.QUARANTINE: ("cope-quarantine-rw", "https://quarantine.storage.railway.internal", "ak-q", "sk-q", "auto", "virtual"),
        BucketRole.COG_ABERTA: ("cope-aberta-rw", "https://aberta.storage.railway.internal", "ak-a", "sk-a", "us-west-2", "path"),
        BucketRole.COG_RESTRITA: ("cope-restrita-rw", "https://restrita.storage.railway.internal", "ak-r", "sk-r", "eu-central-1", "virtual"),
        BucketRole.STAGING: ("cope-staging-rw", "https://staging.storage.railway.internal", "ak-s", "sk-s", "sa-east-1", "path"),
    }
    for role, (bucket, endpoint, ak, sk, region, style) in esperados.items():
        _, bucket_resolvido = backend._obter_client(role)
        assert bucket_resolvido == bucket
        chamada = criados[endpoint]
        assert chamada["aws_access_key_id"] == ak
        assert chamada["aws_secret_access_key"] == sk
        assert chamada["region_name"] == region
        assert chamada["config"].s3["addressing_style"] == style

    # Compatibilidade com validar_segregacao_bucket e scripts/seed_revisitas.py
    assert validar_segregacao_bucket(ClassificacaoCena.ABERTA, "cope-aberta-rw", cfg_railway) == BucketRole.COG_ABERTA
    assert validar_segregacao_bucket(ClassificacaoCena.RESTRITA, "cope-restrita-rw", cfg_railway) == BucketRole.COG_RESTRITA
    from scripts.seed_revisitas import montar_plano

    plano = montar_plano(cfg_railway)
    assert any(i["cog_bucket"] == "cope-aberta-rw" for i in plano)
    assert any(i["cog_bucket"] == "cope-restrita-rw" for i in plano)

    # Fallback para variáveis globais quando overrides estão vazios ou só com espaços
    cfg_fallback = _settings_dev(
        S3_STORAGE_MODE="s3",
        TITILER_MODE="proxy",
        S3_COG_ABERTA_ENDPOINT_URL="   ",
        S3_COG_ABERTA_ACCESS_KEY=" ",
        S3_COG_ABERTA_SECRET_KEY="",
        S3_COG_ABERTA_REGION="  ",
        S3_COG_ABERTA_BUCKET_NAME=" ",
    )
    backend_fb = Boto3S3StorageBackend(cfg_fallback)
    cred = backend_fb._resolver_credenciais(BucketRole.COG_ABERTA)
    assert cred.bucket_nome == "cog-aberta"
    assert cred.endpoint_url == "https://s3-interno.exemplo.local"
    assert cred.access_key == "chave-teste"
    assert cred.secret_key == "segredo-teste"
    assert cred.region == "us-east-1"
    assert cred.addressing_style == "path"


async def test_mover_objeto_cog_clientes_distintos_confirma_sha256_sem_copy_object() -> None:
    cfg = _settings_dev(
        S3_STORAGE_MODE="s3",
        TITILER_MODE="proxy",
        S3_COG_ABERTA_BUCKET_NAME="railway-aberta-01",
        S3_COG_RESTRITA_BUCKET_NAME="railway-restrita-02",
        S3_COG_ABERTA_ENDPOINT_URL="https://aberta.local",
        S3_COG_RESTRITA_ENDPOINT_URL="https://restrita.local",
        S3_COG_ABERTA_ACCESS_KEY="ak-a",
        S3_COG_ABERTA_SECRET_KEY="sk-a",
        S3_COG_RESTRITA_ACCESS_KEY="ak-r",
        S3_COG_RESTRITA_SECRET_KEY="sk-r",
    )
    backend = Boto3S3StorageBackend(cfg)
    stub_aberta = _StubS3Client()
    stub_restrita = _StubS3Client()
    backend._clients[BucketRole.COG_ABERTA] = stub_aberta
    backend._clients[BucketRole.COG_RESTRITA] = stub_restrita

    chave = "cenas/optico/cena_01.cog.tif"
    payload = b"TIFF-SINTETICO-RECLASSIFICACAO"
    stub_aberta.put_object(
        Bucket="railway-aberta-01",
        Key=chave,
        Body=payload,
        ContentType="image/tiff",
        Metadata={"stac_id": "BR-DF-001"},
    )
    stub_aberta.chamadas.clear()

    # IDA: ABERTA -> RESTRITA
    await backend.mover_objeto_cog(
        role_origem=BucketRole.COG_ABERTA,
        role_destino=BucketRole.COG_RESTRITA,
        chave=chave,
    )
    assert ("railway-aberta-01", chave) not in stub_aberta.objetos
    obj_destino = stub_restrita.objetos[("railway-restrita-02", chave)]
    assert obj_destino["Body"] == payload
    assert obj_destino["ContentType"] == "image/tiff"
    assert obj_destino["Metadata"] == {"stac_id": "BR-DF-001"}
    assert [op for op, _ in stub_aberta.chamadas] == ["get_object", "delete_object"]
    assert [op for op, _ in stub_restrita.chamadas] == ["put_object", "get_object"]

    # VOLTA: RESTRITA -> ABERTA
    stub_aberta.chamadas.clear()
    stub_restrita.chamadas.clear()
    await backend.mover_objeto_cog(
        role_origem=BucketRole.COG_RESTRITA,
        role_destino=BucketRole.COG_ABERTA,
        chave=chave,
    )
    assert ("railway-restrita-02", chave) not in stub_restrita.objetos
    assert stub_aberta.objetos[("railway-aberta-01", chave)]["Body"] == payload
    assert [op for op, _ in stub_restrita.chamadas] == ["get_object", "delete_object"]
    assert [op for op, _ in stub_aberta.chamadas] == ["put_object", "get_object"]

    # Integridade SHA-256 divergente: apaga cópia no destino e preserva origem
    class _StubCorrompido(_StubS3Client):
        def get_object(self, **kwargs):
            self.chamadas.append(("get_object", kwargs))
            return {"Body": io.BytesIO(b"BYTES-CORROMPIDOS"), "ContentType": "image/tiff", "Metadata": {}}

    stub_corrompido = _StubCorrompido()
    backend._clients[BucketRole.COG_RESTRITA] = stub_corrompido
    stub_aberta.chamadas.clear()

    with pytest.raises(StorageIndisponivelError, match="SHA-256"):
        await backend.mover_objeto_cog(
            role_origem=BucketRole.COG_ABERTA,
            role_destino=BucketRole.COG_RESTRITA,
            chave=chave,
        )
    assert ("railway-aberta-01", chave) in stub_aberta.objetos
    assert [op for op, _ in stub_aberta.chamadas] == ["get_object"]
    assert ("railway-restrita-02", chave) not in stub_corrompido.objetos
    assert [op for op, _ in stub_corrompido.chamadas] == ["put_object", "get_object", "delete_object"]


async def test_presigned_url_por_papel_clientes_distintos_e_bloqueio_quarentena() -> None:
    cfg = _settings_dev(
        S3_STORAGE_MODE="s3",
        TITILER_MODE="proxy",
        S3_QUARANTINE_BUCKET_NAME="bkt-q",
        S3_COG_ABERTA_BUCKET_NAME="bkt-aberta",
        S3_COG_RESTRITA_BUCKET_NAME="bkt-restrita",
        S3_STAGING_BUCKET_NAME="bkt-staging",
        S3_QUARANTINE_ENDPOINT_URL="https://q.local",
        S3_COG_ABERTA_ENDPOINT_URL="https://a.local",
        S3_COG_RESTRITA_ENDPOINT_URL="https://r.local",
        S3_STAGING_ENDPOINT_URL="https://s.local",
    )
    backend = Boto3S3StorageBackend(cfg)
    stubs = {role: _StubS3Client() for role in BucketRole}
    for role, stub in stubs.items():
        backend._clients[role] = stub

    futuro = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    stubs[BucketRole.STAGING].put_object(
        Bucket="bkt-staging",
        Key="entrega/p1.tif",
        Body=b"tif",
        Metadata={"expira_em_utc": futuro},
    )

    url_aberta = await backend.gerar_url_presignada_interna(BucketRole.COG_ABERTA, "cog/a.tif", ttl_segundos=45)
    url_restrita = await backend.gerar_url_presignada_interna(BucketRole.COG_RESTRITA, "cog/r.tif", ttl_segundos=50)
    url_staging = await backend.gerar_url_presignada_interna(BucketRole.STAGING, "entrega/p1.tif", ttl_segundos=60)

    assert "bkt-aberta/cog/a.tif?exp=45" in url_aberta
    assert "bkt-restrita/cog/r.tif?exp=50" in url_restrita
    assert "bkt-staging/entrega/p1.tif?exp=60" in url_staging

    # Quarentena nunca gera URL pré-assinada nem toca no cliente S3
    with pytest.raises(AcessoNegadoError) as exc:
        await backend.gerar_url_presignada_interna(BucketRole.QUARANTINE, "q/upload.bin", ttl_segundos=30)
    assert exc.value.codigo_erro == "VIOLACAO_SEGREGACAO_BUCKET"
    assert stubs[BucketRole.QUARANTINE].chamadas == []
