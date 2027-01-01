# HANDOFF — Geoportal do COPE (Backend)

## 1. Estado Atual
- **Etapa:** Fase 2 do Painel de Indicadores (`GET /api/v1/indicadores`) concluída sobre o WIP de endurecimento **zero-leak** de cenas `RESTRITA` (sobre `ec4ca4a` / `origin/main`).
- **Contratos preservados e novos:**
  - Zero-leak em `/api/v1/cenas`, `/api/v1/stac/*`, `/api/v1/tiles/*`, `/api/v1/entregas/*`, `/api/v1/pedidos/*` e `GET /api/v1/admin/cenas` mantido intacto.
  - Novo endpoint agregado `GET /api/v1/indicadores` (`periodo=7d|30d|90d|tudo`, `sensor=TODOS|SAR|OPTICO|COMERCIAL`, `limite_rastreabilidade=1..50`) com auditoria leve (`INDICADORES_CONSULTAR`).
  - `SOLICITANTE`: agrega apenas próprios pedidos, entregas e cenas visíveis (`ABERTA` + `RESTRITA` autorizada); `governanca_seguranca: null`; nunca contabiliza `possui_cobertura_acervo_oculta`.
  - `ENGENHEIRO_COPE`: visão operacional completa (funil, tempos, antiduplicidade, concorrência e acervo total); `governanca_seguranca: null`.
  - `ADMIN`: visão gerencial + `governanca_seguranca` (alertas, higiene de contas e auditoria) sem expor dados sensíveis de cenas `RESTRITA`.
- **Schema/dependências:** nenhuma migration alterada (`0004_entregas_admin_b4`) e `requirements.txt` inalterado.

## 2. Validações Executadas
- `.venv/bin/pytest -v` → **`72 passed, 5 skipped in 1.88s`** (5 testes de integração PostGIS pulados por banco local offline).
- `.venv/bin/python -c "from app.main import app; assert '/api/v1/indicadores' in app.openapi()['paths']; print('API OK')"` → **`API OK`**.
- `.venv/bin/alembic heads` → **`0004_entregas_admin_b4 (head)`**.
- `git diff requirements.txt alembic/ GEMINI.md` → **vazio** (sem alterações).

## 3. Pendências e Riscos
- Alterações do endurecimento zero-leak e da Fase 2 de Indicadores ainda estão em WIP local (não commitadas/pushadas para `origin/main`).
- Os 5 testes de integração PostGIS real requerem `docker compose up -d db` ou `DATABASE_URL` ativa.

## 4. Próximo Passo
- Revisar/commitar o WIP, rodar os 5 testes de integração com PostGIS ativo e publicar em `origin/main`, integrando o frontend a `GET /api/v1/indicadores` e `GET /api/v1/admin/cenas`.
