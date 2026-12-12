#!/data/data/com.termux/files/usr/bin/bash
# PY-DEC bot on Android/Termux — one-shot install.
#
# Usage (inside Termux, after copying the project zip to the phone):
#   pkg install -y unzip curl && bash termux-install.sh pydec-bot.zip
#
# What it does: installs Python + uv, unpacks the bot, installs CPython 3.12 and
# 3.14 side by side, asks for the bot token once, and starts the bot under a wake
# lock so Android does not freeze it.

set -e
ZIP="${1:-pydec-bot.zip}"
DIR="$HOME/pydec-bot"

say() { printf '\033[1;36m▸\033[0m %s\n' "$*"; }

command -v python >/dev/null 2>&1 || { say "installing python"; pkg install -y python; }
command -v unzip  >/dev/null 2>&1 || pkg install -y unzip

if ! command -v uv >/dev/null 2>&1; then
  say "installing uv"
  pkg install -y curl || true
  curl -fsSL https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

say "unpacking $ZIP"
rm -rf "$DIR"; mkdir -p "$DIR"
unzip -q -o "$ZIP" -d "$DIR"

say "installing CPython 3.12 and 3.14 (takes a minute)"
uv python install 3.12 3.14
PY312="$(uv python find 3.12)"
PY314="$(uv python find 3.14)"
say "3.12 -> $PY312"
say "3.14 -> $PY314"

if [ ! -f "$DIR/.env" ]; then
  if [ -z "${TELEGRAM_BOT_TOKEN:-}" ]; then
    printf 'Paste the BotFather token: '
    read -r TELEGRAM_BOT_TOKEN
  fi
  printf 'TELEGRAM_BOT_TOKEN=%s\nPYDEC_PY312=%s\nPYDEC_PY314=%s\n' \
    "$TELEGRAM_BOT_TOKEN" "$PY312" "$PY314" > "$DIR/.env"
  chmod 600 "$DIR/.env"
fi

set -a; . "$DIR/.env"; set +a
say "self-test"
cd "$DIR" && "$PY312" -c "import pydec_core, base64, zlib; d=base64.b64encode(zlib.compress(b'print(1)')); r=pydec_core.decode_chain(d); print('ok' if r.layer_count==1 else 'FAIL')"

termux-wake-lock 2>/dev/null || say "note: termux-wake-lock missing, install termux-api for it"
say "starting the bot (leave Termux running; Ctrl-C stops it)"
cd "$DIR" && exec "$PY312" bot.py
