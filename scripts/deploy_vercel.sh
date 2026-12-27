#!/bin/sh
# Деплой демо-стенда на Vercel одной командой (L102).
#
# Берёт FACTORY_VERCEL_TOKEN из .env.real и запускает `vercel deploy --prod`.
# Токен не печатается. Если сеть до api.vercel.com закрыта (curl → 000),
# скрипт честно скажет об этом и не будет висеть.
#
#   sh scripts/deploy_vercel.sh              # прод
#   sh scripts/deploy_vercel.sh --preview    # только превью
#   HTTPS_PROXY=http://127.0.0.1:7897 sh scripts/deploy_vercel.sh   # через прокси

set -eu

cd "$(dirname "$0")/.."

code=$(curl -s -o /dev/null -m 8 -w '%{http_code}' https://api.vercel.com/ || true)
if [ "$code" = "000" ]; then
    echo "api.vercel.com недоступен (000). Включите рабочий VPN или задайте HTTPS_PROXY." >&2
    exit 1
fi
echo "api.vercel.com отвечает: $code"

if [ ! -f .env.real ]; then
    echo "нет .env.real — неоткуда взять FACTORY_VERCEL_TOKEN" >&2
    exit 1
fi

TOKEN=$(grep -m1 '^FACTORY_VERCEL_TOKEN=' .env.real | cut -d= -f2-)
if [ -z "$TOKEN" ]; then
    echo "FACTORY_VERCEL_TOKEN пуст в .env.real" >&2
    exit 1
fi

MODE="--prod"
if [ "${1:-}" = "--preview" ]; then
    MODE=""
fi

# shellcheck disable=SC2086 # MODE намеренно раскрывается как отдельный флаг
exec vercel deploy $MODE --yes --token "$TOKEN"
