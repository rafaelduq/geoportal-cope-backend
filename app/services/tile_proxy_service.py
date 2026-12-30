"""Gatekeeper e proxy reverso autenticado de tiles XYZ, quicklooks e info raster COG."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
import re
from typing import Any

import httpx

from app.core.config import Settings
from app.core.http_client import CHUNK_BYTES, obter_http_client
from app.core.exceptions import (
    RecursoNaoEncontradoError,
    RequisicaoInvalidaError,
    TileServicoIndisponivelError,
)
from app.models.cena_stac import CenaStac, ClassificacaoCena
from app.services.storage_service import (
    StorageBackend,
    gerar_png_sintetico,
    validar_segregacao_bucket,
)

PADRAO_BIDX = re.compile(r"^\d{1,2}(,\d{1,2}){0,3}$")
PADRAO_RESCALE = re.compile(r"^-?\d+(\.\d+)?,-?\d+(\.\d+)?$")


def validar_coordenadas_tile(z: int, x: int, y: int) -> None:
    """Garante índices XYZ válidos no esquema WebMercatorQuad."""
    if z < 0 or z > 24:
        raise RequisicaoInvalidaError("Nível de zoom 'z' deve estar entre 0 e 24.")
    limite = 1 << z
    if x < 0 or x >= limite or y < 0 or y >= limite:
        raise RequisicaoInvalidaError(
            f"Coordenadas de tile (x={x}, y={y}) fora dos limites para zoom z={z}."
        )


def validar_parametros_raster(
    *,
    bidx: str | None = None,
    rescale: str | None = None,
) -> dict[str, str]:
    """Aplica whitelist estrita aos parâmetros encaminhados ao TiTiler interno."""
    params: dict[str, str] = {}
    if bidx is not None and bidx.strip():
        valor = bidx.strip()
        if not PADRAO_BIDX.match(valor):
            raise RequisicaoInvalidaError("Parâmetro 'bidx' inválido (ex.: '1' ou '1,2,3').")
        params["bidx"] = valor
    if rescale is not None and rescale.strip():
        valor = rescale.strip()
        if not PADRAO_RESCALE.match(valor):
            raise RequisicaoInvalidaError("Parâmetro 'rescale' inválido (ex.: '0,255').")
        params["rescale"] = valor
    return params


def headers_cache_seguro(classificacao: str | ClassificacaoCena) -> dict[str, str]:
    """Define cache estrito: no-store para RESTRITA, privado curto para ABERTA."""
    val = classificacao.value if hasattr(classificacao, "value") else str(classificacao)
    if val == ClassificacaoCena.RESTRITA.value:
        return {
            "Cache-Control": "private, no-store, max-age=0",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        }
    return {
        "Cache-Control": "private, max-age=300",
        "X-Content-Type-Options": "nosniff",
    }


def _sanitizar_info_raster(cena: CenaStac, bruto: dict[str, Any]) -> dict[str, Any]:
    """Remove qualquer URL/endpoint interno ou referência Zona 3 da resposta raster."""
    chaves_permitidas = ("bounds", "minzoom", "maxzoom", "band_metadata", "band_descriptions", "dtype", "nodata_type", "width", "height")
    limpo: dict[str, Any] = {
        "cena_id": str(cena.id),
        "classificacao": cena.classificacao,
        "bbox": [float(c) for c in cena.bbox],
        "polarizacoes_disponiveis": list(cena.polarizacoes_disponiveis or []),
    }
    for chave in chaves_permitidas:
        if chave in bruto:
            limpo[chave] = bruto[chave]
    return limpo


async def obter_tile_png(
    *,
    cena: CenaStac,
    z: int,
    x: int,
    y: int,
    bidx: str | None,
    rescale: str | None,
    storage: StorageBackend,
    settings: Settings,
) -> AsyncIterator[bytes]:
    validar_coordenadas_tile(z, x, y)
    params_raster = validar_parametros_raster(bidx=bidx, rescale=rescale)
    role = validar_segregacao_bucket(cena.classificacao, cena.cog_bucket, settings)

    if settings.TITILER_MODE == "mock":
        png = gerar_png_sintetico(f"tile|{cena.id}|{z}|{x}|{y}", largura=256, altura=256)

        async def _stream_mock() -> AsyncIterator[bytes]:
            yield png

        return _stream_mock()

    url_presignada = await storage.gerar_url_presignada_interna(
        role,
        cena.cog_key,
        ttl_segundos=settings.S3_PRESIGNED_TTL_SECONDS,
    )
    endpoint = f"{settings.TITILER_INTERNAL_URL.rstrip('/')}/cog/tiles/WebMercatorQuad/{z}/{x}/{y}.png"
    params = {"url": url_presignada, **params_raster}

    stack = AsyncExitStack()
    resp: httpx.Response | None = None
    try:
        client = await stack.enter_async_context(
            obter_http_client(settings.TITILER_TIMEOUT_SECONDS)
        )
        if hasattr(client, "stream"):
            resp = await stack.enter_async_context(
                client.stream("GET", endpoint, params=params)
            )
            if resp.status_code != 200:
                raise TileServicoIndisponivelError()

            iter_bytes = resp.aiter_bytes(CHUNK_BYTES)
            prefixo = bytearray()
            async for chunk in iter_bytes:
                if chunk:
                    prefixo.extend(chunk)
                    if len(prefixo) >= 8:
                        break
            if not bytes(prefixo).startswith(b"\x89PNG"):
                raise TileServicoIndisponivelError()

            async def _stream_proxy() -> AsyncIterator[bytes]:
                try:
                    if prefixo:
                        yield bytes(prefixo)
                    async for chunk in iter_bytes:
                        if chunk:
                            yield chunk
                except httpx.HTTPError:
                    return
                finally:
                    await stack.aclose()

            return _stream_proxy()

        resp = await client.get(endpoint, params=params)
        if resp.status_code != 200 or not resp.content.startswith(b"\x89PNG"):
            raise TileServicoIndisponivelError()
        dados = resp.content

        async def _stream_fallback() -> AsyncIterator[bytes]:
            try:
                yield dados
            finally:
                await stack.aclose()

        return _stream_fallback()
    except TileServicoIndisponivelError:
        await stack.aclose()
        raise
    except httpx.HTTPError as exc:
        await stack.aclose()
        # Mensagem fixa em pt-BR: nunca interpolar exceção httpx contendo URL interna/assinada.
        raise TileServicoIndisponivelError() from exc


async def obter_quicklook_png(
    *,
    cena: CenaStac,
    storage: StorageBackend,
    settings: Settings,
) -> bytes:
    role = validar_segregacao_bucket(cena.classificacao, cena.cog_bucket, settings)

    if cena.thumbnail_key:
        try:
            dados = await storage.obter_bytes(role, cena.thumbnail_key)
            if dados.startswith(b"\x89PNG"):
                return dados
        except RecursoNaoEncontradoError:
            pass

    if settings.TITILER_MODE == "mock":
        return gerar_png_sintetico(f"quicklook|{cena.id}", largura=128, altura=128)

    url_presignada = await storage.gerar_url_presignada_interna(
        role,
        cena.cog_key,
        ttl_segundos=settings.S3_PRESIGNED_TTL_SECONDS,
    )
    endpoint = f"{settings.TITILER_INTERNAL_URL.rstrip('/')}/cog/preview.png"
    try:
        async with obter_http_client(settings.TITILER_TIMEOUT_SECONDS) as client:
            resp = await client.get(endpoint, params={"url": url_presignada, "max_size": "512"})
        if resp.status_code != 200 or not resp.content.startswith(b"\x89PNG"):
            raise TileServicoIndisponivelError()
        return resp.content
    except TileServicoIndisponivelError:
        raise
    except httpx.HTTPError as exc:
        raise TileServicoIndisponivelError() from exc


async def obter_info_raster(
    *,
    cena: CenaStac,
    storage: StorageBackend,
    settings: Settings,
) -> dict[str, Any]:
    role = validar_segregacao_bucket(cena.classificacao, cena.cog_bucket, settings)

    if settings.TITILER_MODE == "mock":
        return _sanitizar_info_raster(
            cena,
            {
                "bounds": [float(c) for c in cena.bbox],
                "minzoom": 4,
                "maxzoom": 14,
                "dtype": "uint16",
                "band_descriptions": [[str(i + 1), p] for i, p in enumerate(cena.polarizacoes_disponiveis or [])],
            },
        )

    url_presignada = await storage.gerar_url_presignada_interna(
        role,
        cena.cog_key,
        ttl_segundos=settings.S3_PRESIGNED_TTL_SECONDS,
    )
    endpoint = f"{settings.TITILER_INTERNAL_URL.rstrip('/')}/cog/info"
    try:
        async with obter_http_client(settings.TITILER_TIMEOUT_SECONDS) as client:
            resp = await client.get(endpoint, params={"url": url_presignada})
        if resp.status_code != 200:
            raise TileServicoIndisponivelError()
        return _sanitizar_info_raster(cena, resp.json())
    except TileServicoIndisponivelError:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise TileServicoIndisponivelError() from exc
