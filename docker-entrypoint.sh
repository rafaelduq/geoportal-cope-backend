#!/bin/sh
set -e

echo "[COPE-API] Aplicando migrations Alembic (fail-closed)..."
alembic upgrade head

if [ "${RUN_SEED_ON_STARTUP:-false}" = "true" ]; then
  echo "[COPE-API] Executando seed sintético idempotente (DEV)..."
  python -m app.seed
fi

echo "[COPE-API] Iniciando Uvicorn na porta ${PORT:-8000}..."
exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-8000}" \
  --workers 1 \
  --proxy-headers \
  --forwarded-allow-ips="*"
