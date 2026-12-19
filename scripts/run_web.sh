#!/usr/bin/env bash
# Запуск Control Room с ключами и системным прокси (macOS VPN).
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -f .env.real ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env.real
  set +a
fi

# curl/httpx не используют системный прокси macOS автоматически: без этого
# api.telegram.org и api.vercel.com недоступны, хотя браузер их открывает.
if [ -z "${HTTPS_PROXY:-}" ] && command -v scutil >/dev/null 2>&1; then
  eval "$(scutil --proxy | awk '
    /HTTPSProxy/  { h=$3 }
    /HTTPSPort/   { p=$3 }
    /HTTPSEnable/ { e=$3 }
    END {
      if (e == 1 && h != "" && p != "")
        printf "export HTTPS_PROXY=http://%s:%s; export HTTP_PROXY=http://%s:%s; export NO_PROXY=127.0.0.1,localhost", h, p, h, p
    }')"
fi

echo "proxy: ${HTTPS_PROXY:-none} · llm: ${FACTORY_LLM_BACKEND:-mock}"
exec .venv/bin/python -m uvicorn factory.web.app:app \
  --host "${HOST:-127.0.0.1}" --port "${PORT:-8000}"
