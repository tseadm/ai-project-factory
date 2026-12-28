#!/bin/sh
# Положить одну переменную в секреты проекта Vercel (production), не печатая значение.
#
#   sh scripts/set_vercel_env.sh FACTORY_DATABASE_URL
#   # вставьте значение — ввод не отображается; переменная уезжает в Vercel
#   sh scripts/deploy_vercel.sh          # стенд подхватит её только после деплоя
#
# Значение читается со stdin, поэтому не попадает ни в историю шелла, ни в argv
# процессов. Токен Vercel берётся из .env.real и тоже никуда не печатается.
#
# Сеть: api.vercel.com доступен только через прокси этой машины, поэтому
#   HTTPS_PROXY=http://127.0.0.1:12450 sh scripts/set_vercel_env.sh NAME
set -eu

cd "$(dirname "$0")/.."

NAME="${1:-}"
if [ -z "$NAME" ]; then
    echo "нужно имя переменной: set_vercel_env.sh FACTORY_DATABASE_URL" >&2
    exit 2
fi

if [ ! -f .env.real ]; then
    echo "нет .env.real — неоткуда взять FACTORY_VERCEL_TOKEN" >&2
    exit 1
fi
TOKEN=$(grep -m1 '^FACTORY_VERCEL_TOKEN=' .env.real | cut -d= -f2- | tr -d '"'"'"'')
if [ -z "$TOKEN" ]; then
    echo "FACTORY_VERCEL_TOKEN пуст в .env.real" >&2
    exit 1
fi

if [ ! -f .vercel/project.json ]; then
    echo "нет .vercel/project.json — проект не привязан (vercel link)" >&2
    exit 1
fi
PROJECT=$(python3 -c 'import json;print(json.load(open(".vercel/project.json"))["projectId"])')
TEAM=$(python3 -c 'import json;print(json.load(open(".vercel/project.json"))["orgId"])')

# Значение — со stdin: так оно не окажется ни в argv, ни в истории.
# `|| true` — потому что `read` возвращает 1 на последней строке без перевода
# строки (частый случай: `pbpaste > file`), а `set -e` молча ронял установку.
if [ -t 0 ]; then
    printf '%s: ' "$NAME" >&2
    stty -echo
    IFS= read -r VALUE || true
    stty echo
    printf '\n' >&2
else
    IFS= read -r VALUE || true
fi
VALUE=${VALUE%"${VALUE##*[![:space:]]}"}
if [ -z "$VALUE" ]; then
    echo "пустое значение — переменную не трогаю" >&2
    exit 1
fi

VERCEL_TOKEN="$TOKEN" VALUE="$VALUE" NAME="$NAME" PROJECT="$PROJECT" TEAM="$TEAM" \
python3 - <<'PY'
# from __future__ — чтобы скрипт работал и на системном python3 3.9 (macOS):
# аннотации вида `dict | None` без него — ошибка TypeError на 3.9.
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

token = os.environ["VERCEL_TOKEN"]
name = os.environ["NAME"]
value = os.environ["VALUE"]
project = os.environ["PROJECT"]
team = os.environ["TEAM"]

base = f"https://api.vercel.com/v10/projects/{project}/env?teamId={team}"
headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def call(url: str, method: str, payload: dict | None = None):  # noqa: ANN201
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        return exc.code, {"detail": exc.read().decode()[:300]}


body = {"key": name, "value": value, "type": "encrypted", "target": ["production"]}
code, _ = call(base, "POST", body)
if code in (200, 201):
    print(f"{name}: создана (production)")
    raise SystemExit(0)

# Уже есть — обновляем значение, а не плодим дубль.
_, listing = call(f"https://api.vercel.com/v9/projects/{project}/env?teamId={team}", "GET")
envs = listing.get("envs") if isinstance(listing, dict) else None
match = next((e for e in envs or [] if e.get("key") == name), None)
if match is None:
    print(f"{name}: не удалось создать (HTTP {code})")
    raise SystemExit(1)
code, _ = call(f"https://api.vercel.com/v9/projects/{project}/env/{match['id']}?teamId={team}",
               "PATCH", {"value": value, "target": ["production"]})
print(f"{name}: обновлена (HTTP {code})")
raise SystemExit(0 if code == 200 else 1)
PY
