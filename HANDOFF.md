# HANDOFF — Geoportal do COPE (Backend)

## 1. Estado Atual
- **Etapa atual:** B4 em *WIP* (entregas em `staging-deliveries`, governança `ADMIN` e `PacoteIncidenteETIR`) sobre `c830b20` (`main`).
- **Histórico de handoffs por etapa:**
  - **B1** (`71afe40`, concluída e validada no Railway): [docs/handoffs/B1.md](docs/handoffs/B1.md)
  - **B2** (`14b04df`, concluída em `main`): [docs/handoffs/B2.md](docs/handoffs/B2.md)
  - **B3** (`c830b20`, concluída em `main`): [docs/handoffs/B3.md](docs/handoffs/B3.md)
  - **B4** (*WIP* local): [docs/handoffs/B4.md](docs/handoffs/B4.md)
- **Migrations presentes:** `0001_fundacao_b1.py`, `0002_catalogo_stac_indices_b2.py`, `0003_pedidos_fila_cope_b3.py`, `0004_entregas_admin_b4.py`.
- **Contratos preservados:** 3 perfis (`SOLICITANTE`, `ENGENHEIRO_COPE`, `ADMIN`, sem CCOI), sistemas dinâmicos no banco, segurança *fail-closed* (`!= ATIVA` negado, `SILENCIOSO` omite `RESTRITA`, `DESCOBERTA_LIBERACAO` apenas grade `0,5°`, `ADMIN` bloqueado em `RESTRITA` com `VIOLACAO_SEGREGACAO_ADMIN`), auditoria *append-only*, conector Zona 3 em modo `mock`.

## 2. Validações Executadas
- `git status -sb && git log -n 3 --oneline` → `## main...origin/main`, último commit `c830b20`, B4 em *WIP* (incluindo `M GEMINI.md`).
- `.venv/bin/pytest -q` → `64 passed, 5 skipped in 1.14s` (5 testes de integração pulados sem PostGIS local).
- `app.openapi()['paths']` → 43 caminhos registrados (rotas B1–B4 carregam sem erro).
- Railway (`production`, `athletic-stillness`): apenas B1 validada em runtime (`postgis-db` privado PG 16.4 + PostGIS 3.4, `/health` 200 OK e smoke test *fail-closed* aprovado).

## 3. Pendências, Riscos e Ambiente Necessário
- Deploy/migrations `0002`–`0004` pendentes de execução no PostGIS do Railway.
- 5 testes de integração pulados localmente por falta de Docker/PostGIS local (`docker compose up -d db`).
- Buckets S3 segregados (`cog-aberta`, `cog-restrita`, `staging-deliveries` com TTL, `quarantine`) e variáveis `S3_*` necessários para staging/download real.
- Variáveis de ambiente (nomes, sem valores): `APP_ENV`, `DATABASE_URL`, `AUTH_MODE`, `JWT_SECRET_KEY`, `OPERATIONAL_CONNECTOR_MODE`, `RUN_SEED_ON_STARTUP`, `CORS_ORIGINS`, `S3_*`.

## 4. Próximo Passo Objetivo
- Revisar `git diff` (incluindo `GEMINI.md`), commitar o *WIP* da **Etapa B4**, enviar para `origin/main`, acompanhar o deploy e as migrations `0002`–`0004` no Railway e rodar smoke test ponta a ponta de `/api/v1/entregas` e `/api/v1/admin` (incluindo `pacote-etir`).
