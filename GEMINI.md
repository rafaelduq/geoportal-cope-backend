# Regras do Backend — Geoportal do COPE

- **Idioma:** responder, documentar e nomear erros voltados ao usuário em pt-BR.
- **Stack obrigatória:** Python 3.12 + FastAPI + SQLAlchemy 2.0 (async) + Alembic + PostgreSQL/PostGIS + Pydantic v2 + Pytest.
- **Portabilidade total (Railway → Servidores Físicos):** empacotar com `Dockerfile` padrão e `docker-compose.yml`. Zero dependência proprietária do Railway e zero segredos *hardcoded* (tudo via variáveis de ambiente).
- **Arquitetura de armazenamento:** o Geoportal armazena apenas versões leves em **COG** (buckets segregados `cog-aberta` e `cog-restrita`) e entregas temporárias em `staging-deliveries` (com TTL). O dado bruto/original permanece nos servidores operacionais (Zona 3), acessados exclusivamente via interface `SpaceSystemConnector` (`mock` no Railway).
- **Domínio e perfis:** apenas 3 perfis (`SOLICITANTE`, `ENGENHEIRO_COPE`, `ADMIN`) — **sem CCOI**. Sistemas espaciais são cadastráveis dinamicamente no banco (nunca enums fixos).
- **Segurança *fail-closed* obrigatória (server-side):**
  - Contas com `status_conta` diferente de `ATIVA` (`INATIVA` ou `BLOQUEADA`) têm qualquer requisição negada.
  - Projeção discriminada de cenas `RESTRITA` no servidor: em escopo `SILENCIOSO`, omitir completamente; em `DESCOBERTA_LIBERACAO`, retornar apenas o envelope regional aproximado (grade de 0,5°), nunca `bbox` real, geometria exata, miniatura, URL COG ou `file:checksum`.
  - Segregação de funções: `ADMIN` é bloqueado no servidor de baixar, recortar ou visualizar tiles de cenas `RESTRITA`.
  - Auditoria *append-only* (sem `UPDATE`/`DELETE` em logs) e estrutura pronta para exportação `PacoteIncidenteETIR`.
- **Ambiente DEV:** usar exclusivamente dados sintéticos (Brasil), nunca imagens reais ou credenciais corporativas.
- **Validação obrigatória ao fim de cada etapa:** rodar `pytest` e verificar inicialização limpa da API e das migrations.
- **Não crie arquivos de código nem instale pacotes antes da aprovaçao de um plano de execuçao**