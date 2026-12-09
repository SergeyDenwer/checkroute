#!/bin/bash
# API + Mini App (FastAPI). Слушает только localhost — наружу через туннель.
cd "$(dirname "$0")"
source venv/bin/activate
set -a; source .env; set +a
exec uvicorn api:app --host 127.0.0.1 --port "${API_PORT:-8787}" --proxy-headers --log-level warning
