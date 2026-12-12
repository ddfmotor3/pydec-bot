#!/usr/bin/env bash
# Install the PY-DEC bot on a Linux box (VPS, home server, container).
# Creates a venv-free setup: the bot is standard library only, it just needs the
# two interpreters and a .env file.
set -euo pipefail

cd "$(dirname "$0")"

say() { printf '\033[1;36m▸\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m✘\033[0m %s\n' "$*" >&2; exit 1; }

need_py() { command -v "$1" >/dev/null 2>&1; }

PY312=""
PY314=""

for c in python3.12 python3; do
  if need_py "$c" && "$c" -c 'import sys;sys.exit(0 if sys.version_info[:2]==(3,12) else 1)' 2>/dev/null; then
    PY312="$(command -v "$c")"; break
  fi
done
for c in python3.14; do
  if need_py "$c"; then PY314="$(command -v "$c")"; fi
done

if [ -z "$PY312" ] || [ -z "$PY314" ]; then
  if command -v uv >/dev/null 2>&1; then
    say "installing interpreters with uv"
    uv python install 3.12 3.14
  else
    say "uv not found — installing it into ~/.local/bin"
    curl -fsSL https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
    uv python install 3.12 3.14
  fi
  [ -n "$PY312" ] || PY312="$(uv python find 3.12)"
  [ -n "$PY314" ] || PY314="$(uv python find 3.14)"
fi

say "python 3.12 -> $PY312"
say "python 3.14 -> $PY314"

if [ ! -f .env ]; then
  cp .env.example .env
  say "wrote .env — put the BotFather token in TELEGRAM_BOT_TOKEN"
fi

# shellcheck disable=SC1091
set -a; . ./.env; set +a
export PYDEC_PY312="$PY312" PYDEC_PY314="$PY314"

if [ -z "${TELEGRAM_BOT_TOKEN:-}" ]; then
  die "TELEGRAM_BOT_TOKEN is empty in .env — get one from @BotFather first"
fi

say "self-test"
"$PY312" test/selftest.py

say "starting the bot (Ctrl-C to stop)"
exec "$PY312" bot.py
