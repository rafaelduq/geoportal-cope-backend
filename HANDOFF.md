# HANDOFF — Geoportal do COPE (Backend)

## 1. Estado Atual
- **Etapa:** B4 (`0.4.0`) + Zona 2 (PostGIS + MinIO + TiTiler) validadas no Railway. Último commit publicado: `6a85c51`.
- **WIP (não commitado):** `scripts/__init__.py` e `scripts/seed_revisitas.py` (CLI fora do boot; `app/main.py` e `app/seed.py` intactos).
  - Uso: `python -m scripts.seed_revisitas [--dry-run] [--limpar]`.
  - 15 cenas `REV-{DF,AM,FN,RJ}-NN` (3–4 revisitas/região; SAR/ÓPTICO/MSI; ABERTA/RESTRITA com `origem_restricao`), upsert por `stac_id`.
  - Em `S3_STORAGE_MODE=s3`: GeoTIFF EPSG:4326 256×256 RGB uint8 tiled (stdlib `struct`) + PNG no bucket segregado; SHA-256 calculado sobre bytes relidos do storage. Cliente via `Boto3S3StorageBackend._obter_client` (sem alterar `storage_service.py`).
  - `--limpar`: só `REV-%`; cenas com vínculos em `pedidos_imageamento`/`jobs_entrega` são preservadas e listadas (exit 3). `SINTETICO-BR-*` nunca tocadas.
- Contratos preservados: 3 perfis, fail-closed, envelope 0,5°, segregação ADMIN, auditoria append-only, conector `mock`.

## 2. Validações Executadas
- `py_compile` OK; `import scripts.seed_revisitas` OK.
- `python -m scripts.seed_revisitas --dry-run` → 15 cenas, 196902 B cada, exit 0.
- `.venv/bin/pytest -q` → `64 passed, 5 skipped`.
- NÃO executado: upsert real no banco/MinIO; leitura do GeoTIFF em GDAL/TiTiler (sem GDAL/PIL/rasterio locais).

## 3. Pendências e Riscos
- Validar o GeoTIFF no TiTiler (`/cog/info`) e o Swipe após rodar com `S3_STORAGE_MODE=s3` (precisa `DATABASE_URL`, `S3_ENDPOINT_URL`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`).
- Seed base precisa existir (sistemas `COPE-SAR-X1`, `COPE-OPT-BR1`, `COPE-MSI-AMZ1`).
- Em modo `mock` o script grava só no banco (objetos não persistem).
- `docker-compose.yml` ainda aponta `minio/minio:latest` (migrar para `pgsty/minio`).

## 4. Próximo Passo
- Rodar o script contra o ambiente com S3 real, conferir `/cog/info` e tiles das cenas `REV-*`; depois seguir B5 (frontend).
