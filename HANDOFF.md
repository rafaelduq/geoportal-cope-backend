# HANDOFF — Geoportal do COPE (Backend)

## 1. Estado Atual
- **Etapa:** Migração de storage em `production` (`athletic-stillness` / `30d43af6-a7d9-432f-8812-86e666fc8e5e`) **100% concluída**: `minio-storage` e `minio-data` removidos definitivamente; **4 Railway Storage Buckets privados** (`sjc`, `urlStyle: virtual`, `REGION: auto`) ativos.
- **Serviços ativos (4):**
  - `geoportal-cope-backend` (`7cbd9951-63b6-4193-8128-780c5720b2fe`, `SUCCESS`, intocado neste passo).
  - `titiler-cog` (`8297d97a-b49a-489d-af77-47a5711abd16`, `SUCCESS`, privado `Domains: none` / `TCP proxies: none`, `sleepApplication: true`, perfil enxuto de RAM aplicado).
  - `postgis-db` (`ebdca0ab-08d1-4e2b-ad9e-226cc50fb236`, `SUCCESS`, volume `postgis-data` 5000 MB).
  - `geoportal-cope` (`6543a8b2-c358-4a11-b84c-7c55bd9f2100`, `SUCCESS`).
- **Buckets (4):** `quarantine` (`quarantine-sbn7nkygcqey8v`), `cog-aberta` (`cog-aberta-psezuestdezczu`), `cog-restrita` (`cog-restrita-ftwcn7vnwtzu`), `staging-deliveries` (`staging-deliveries-90hev6`).

## 2. Validações Executadas
- Remoção confirmada via `describe-environment`: `Services (4)`, `Volumes (1: postgis-data)`, `Buckets (4)`; `minio-storage` e `minio-data` ausentes.
- `GET /health` pós-remoção → `HTTP 200`, `banco_postgis: ok`, `storage_s3.modo: s3`, `disponivel: true`, 4/4 buckets `true`.
- Tile `REV-RJ-01` via proxy autenticado pós-redeploy do `titiler-cog` → `info=200`, `tile=200` (`937B`, PNG válido).
- Validação anterior (mesmo deployment do backend): `RESTRITA` (`REV-RJ-04`) `200`, `ADMIN` em `RESTRITA` `403`, reclassificação ida/volta `200` com SHA-256, entrega `staging-deliveries` `200`/`206` com `Accept-Ranges: bytes` e `X-Content-SHA256`.

## 3. Pendências e Riscos
- **WIP local ainda não commitado em `origin/main`:** `app/core/config.py`, `app/services/storage_service.py`, `tests/test_storage_service.py`, `docker-compose.yml`, `.env.example`, `HANDOFF.md`. Commitar/pushar para manter deploys futuros via GitHub alinhados com `production`.
- **App Sleeping + Rede Privada no `titiler-cog`:** habilitado (`sleepApplication: true`). Na 1ª requisição após hibernação, o *cold boot* pode devolver `502` enquanto o container sobe (~2–3s); opcionalmente adicionar 1 retry curto em `tile_proxy_service.py` ao commitar o WIP.

## 4. Próximo Passo
- Commitar e enviar o WIP local para `origin/main` (e prosseguir com Etapa B5 / frontend).
