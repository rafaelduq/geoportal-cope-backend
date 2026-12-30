# HANDOFF — Geoportal do COPE (Backend)

## 1. Estado Atual
- **Etapa:** B4 (`0.4.0`) + Zona 2 (PostGIS + MinIO + TiTiler) validadas no Railway (`athletic-stillness` / `production`). Último commit publicado: `9c51be1` (`6a85c51` anterior).
- **Perfil de baixo consumo de RAM aplicado em `production` (2026-12-30):**
  - `titiler-cog`: `WEB_CONCURRENCY=1`, `WORKERS_PER_CORE=1`, `MAX_WORKERS=1`, `GDAL_CACHEMAX=32`, `VSI_CACHE=TRUE`, `VSI_CACHE_SIZE=67108864`, `GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR`, `GDAL_HTTP_MERGE_CONSECUTIVE_RANGES=YES`, `MALLOC_ARENA_MAX=2`. App Sleeping (`sleepApplication: true`) já ativo. Sem domínio público/TCP proxy.
  - `geoportal-cope-backend`: `MALLOC_ARENA_MAX=2`, `S3_STORAGE_MODE=s3`. App Sleeping (`sleepApplication: true`) já ativo.
- **WIP local (não commitado):** `scripts/__init__.py` e `scripts/seed_revisitas.py` (conforme etapa anterior).
- Contratos preservados: 3 perfis, fail-closed, envelope 0,5°, segregação ADMIN, auditoria append-only, conector `mock`.

## 2. Validações Executadas
- `accept-deploy` em `production` (patch `61d7592b-26e0-408b-a40d-bfe4802af8e8`) — apenas `titiler-cog` e `geoportal-cope-backend` alterados.
- `titiler-cog` deploy `59723421-99e6-40ef-a72f-7106c29e670e` → `SUCCESS` (us-west2, interno).
- `geoportal-cope-backend` deploy `ceaead99-0bf5-43c1-8302-364b04005e9d` → `SUCCESS` (us-west2).
- `GET https://geoportal-cope-backend-production.up.railway.app/health` → `HTTP 200`, `banco_postgis: ok`, `storage_s3.modo: s3`, `disponivel: true` (todos os 4 buckets OK).

## 3. Pendências e Riscos
- Logs detalhados de inicialização não foram expostos por uma tool específica neste MCP; validar logs no dashboard/CLI se quiser confirmar número de workers do uvicorn/gunicorn no `titiler-cog`.
- Validar GeoTIFF das cenas `REV-*` no TiTiler (`/cog/info`) e seguir B5 (frontend).
- `docker-compose.yml` ainda aponta `minio/minio:latest` (migrar para `pgsty/minio`).

## 4. Próximo Passo
- Confirmar no dashboard do Railway a redução de RAM ociosa/em uso de `titiler-cog` e `geoportal-cope-backend`; depois prosseguir com validação `/cog/info` e B5.
