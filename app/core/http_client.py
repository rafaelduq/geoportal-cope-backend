"""Cliente HTTP assíncrono compartilhado no ciclo de vida da aplicação."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

CHUNK_BYTES = 65536
LIMITES_HTTP = httpx.Limits(max_connections=20, max_keepalive_connections=5)

_client: httpx.AsyncClient | None = None


async def iniciar_http_client(timeout: float) -> None:
    """Inicializa o cliente httpx compartilhado durante o startup (lifespan)."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=timeout,
            limits=LIMITES_HTTP,
        )


async def encerrar_http_client() -> None:
    """Fecha conexões e libera recursos do cliente httpx no shutdown (lifespan)."""
    global _client
    if _client is not None:
        client = _client
        _client = None
        await client.aclose()


@asynccontextmanager
async def obter_http_client(timeout: float) -> AsyncIterator[httpx.AsyncClient]:
    """Retorna o cliente compartilhado ou cria um cliente efêmero com os mesmos limites.

    O fallback efêmero evita prender um cliente global a um event loop diferente
    em testes unitários executados sem lifespan.
    """
    if _client is not None:
        yield _client
        return

    async with httpx.AsyncClient(timeout=timeout, limits=LIMITES_HTTP) as client:
        yield client
