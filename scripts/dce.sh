#!/bin/sh
# Обёртка над Design Contract Enforcer (проект aidesign).
#
# Ставится в PATH копией — тогда FACTORY_DCE_BIN можно не задавать (пустое
# значение означает «взять `dce` из PATH»):
#
#   cp scripts/dce.sh ~/.local/bin/dce && chmod +x ~/.local/bin/dce
#
# Можно и без установки, указав путь явно:
#
#   FACTORY_DCE_BIN=./scripts/dce.sh
#
# Почему обёртка, а не голый бинарь: у пакета `@design-contract-enforcer/cli`
# шебанг `#!/usr/bin/env node`, а `node` в PATH может оказаться 21-м (в нём нет
# `node:sqlite`, и CLI падает с ERR_UNKNOWN_BUILTIN_MODULE). Обёртка сама находит
# node >= 22 и запускает CLI.
#
# Откуда берётся CLI (первый найденный):
#   1. DCE_CLI_JS — путь к main.js, задаётся вручную;
#   2. собранный монорепо aidesign: $DCE_AIDESIGN_DIR/packages/cli/dist/src/main.js
#      (свежее опубликованного пакета: правки видны сразу после pnpm build);
#   3. npm-копия пакета: $DCE_NPM_PREFIX/lib/node_modules/@design-contract-enforcer/
#      cli/dist/src/main.js — работает без aidesign; ставится командой
#      npm i -g --prefix ~/.npm-global @design-contract-enforcer/cli
#
# Переопределяется окружением:
#   DCE_AIDESIGN_DIR — каталог aidesign (по умолчанию ~/Downloads/aidesign)
#   DCE_NPM_PREFIX   — префикс npm (по умолчанию ~/.npm-global)
#   DCE_CLI_JS       — конкретный main.js CLI
#   DCE_NODE_BIN     — конкретный бинарь node >= 22
#
# Нужен установленный Google Chrome: на darwin Playwright идёт в канал `chrome`
# (встроенный Chromium им не поддерживается). Переопределяется DCE_BROWSER_CHANNEL.
set -e

AIDESIGN="${DCE_AIDESIGN_DIR:-$HOME/Downloads/aidesign}"
NPM_PREFIX="${DCE_NPM_PREFIX:-$HOME/.npm-global}"
NODE_BIN="${DCE_NODE_BIN:-}"

if [ -z "$NODE_BIN" ]; then
    for candidate in \
        "$HOME/.nvm/versions/node/v22.23.5/bin/node" \
        "$HOME/.nvm/versions/node/v22.14.0/bin/node" \
        "/opt/homebrew/bin/node" \
        "/usr/local/bin/node"
    do
        if [ -x "$candidate" ]; then
            NODE_BIN="$candidate"
            break
        fi
    done
fi
if [ -z "$NODE_BIN" ]; then
    echo "dce: не найден node >= 22 (задайте DCE_NODE_BIN)" >&2
    exit 2
fi

CLI="${DCE_CLI_JS:-}"
if [ -z "$CLI" ]; then
    for candidate in \
        "$AIDESIGN/packages/cli/dist/src/main.js" \
        "$NPM_PREFIX/lib/node_modules/@design-contract-enforcer/cli/dist/src/main.js"
    do
        if [ -f "$candidate" ]; then
            CLI="$candidate"
            break
        fi
    done
fi
if [ -z "$CLI" ] || [ ! -f "$CLI" ]; then
    echo "dce: не найден CLI (искали в $AIDESIGN и $NPM_PREFIX)" >&2
    echo "dce: поставьте пакет: npm i -g --prefix $NPM_PREFIX @design-contract-enforcer/cli" >&2
    echo "dce: или соберите монорепо: cd $AIDESIGN && pnpm install && pnpm build" >&2
    exit 2
fi

exec "$NODE_BIN" "$CLI" "$@"
