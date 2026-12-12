#!/data/data/com.termux/files/usr/bin/bash
# PY-DEC bot on Android/Termux — one-shot install.
#
# Run it inside the project folder (the one you got from GitHub's "Download ZIP"):
#   pkg install -y unzip
#   unzip pydec-bot-main.zip -d pydec-bot
#   cd pydec-bot && bash termux-install.sh
#
# Or point it at a zip:
#   bash termux-install.sh /sdcard/Download/pydec-bot.zip
#
# Android has no uv/python-build-standalone builds, so this uses Termux packages.
# Termux main ships Python 3.14; the TUR repository has 3.11 and 3.12 as separate
# packages. With all three installed the bot decodes marshal from 3.11, 3.12 and
# 3.14 (3.11 matters most: PyObfuscate payloads are usually 3.11). With one, it
# still decodes every base64/base32/zlib/bz2/lzma/pickle chain and says plainly
# when a marshal layer is from a different Python version.

set -e

ZIP="${1:-}"
DIR=""

say()  { printf '\033[1;36m▸\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!\033[0m %s\n' "$*"; }

# ---- where are the files ------------------------------------------------
if [ -n "$ZIP" ] && [ -f "$ZIP" ]; then
  say "unpacking $ZIP"
  DIR="$HOME/pydec-bot"
  rm -rf "$DIR"; mkdir -p "$DIR"
  command -v unzip >/dev/null 2>&1 || pkg install -y unzip
  unzip -q -o "$ZIP" -d "$DIR"
else
  DIR="$(cd "$(dirname "$0")" && pwd)"
  say "using the files in $DIR"
fi

for f in bot.py pydec_core.py worker.py; do
  [ -f "$DIR/$f" ] || { echo "✘ $f not found in $DIR — run this from inside the project folder"; exit 1; }
done

# ---- python -------------------------------------------------------------
say "installing Termux python (this may take a minute)"
pkg install -y python >/dev/null

PY="$(command -v python3 || command -v python)"
[ -n "$PY" ] || { echo "✘ python still not found"; exit 1; }
VER="$("$PY" -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])')"
say "termux python $VER  ($PY)"

# ---- extra interpreters 3.11 and 3.12 from the TUR repository -----------
missing=""
for v in 3.11 3.12; do
  command -v "python$v" >/dev/null 2>&1 || missing="$missing python$v"
done
if [ -n "$missing" ]; then
  say "trying to add$missing from TUR (optional, may take a few minutes)"
  if pkg install -y tur-repo >/dev/null 2>&1 && pkg install -y $missing >/dev/null 2>&1; then
    say "installed:$missing"
  else
    warn "could not install$missing — the bot keeps running on $VER"
    warn "marshal layers from a missing version are reported honestly, not decoded"
  fi
fi

FOUND="$("$PY" - <<'PYLIST'
import glob, os
out = []
for name in ("python3.11", "python3.12", "python3.13", "python3.14"):
    for d in os.environ.get("PATH", "").split(":"):
        p = os.path.join(d, name)
        if os.path.exists(p):
            out.append(name)
            break
print(" ".join(out) or "none")
PYLIST
)"
say "interpreters on PATH: $FOUND"

# ---- token --------------------------------------------------------------
if [ ! -f "$DIR/.env" ]; then
  TOKEN="${TELEGRAM_BOT_TOKEN:-}"
  if [ -z "$TOKEN" ]; then
    printf 'Paste the BotFather token: '
    read -r TOKEN
  fi
  [ -n "$TOKEN" ] || { echo "✘ no token given"; exit 1; }
  printf 'TELEGRAM_BOT_TOKEN=%s\n' "$TOKEN" > "$DIR/.env"
  chmod 600 "$DIR/.env"
  say "token saved to $DIR/.env (mode 600)"
fi

set -a; . "$DIR/.env"; set +a

# ---- self-test ----------------------------------------------------------
say "self-test"
cd "$DIR"
"$PY" - <<'PYTEST'
import base64, zlib, sys
sys.path.insert(0, ".")
import pydec_core
src = b"print('termux ok')\n"
blob = base64.b64encode(zlib.compress(src))
r = pydec_core.decode_chain(blob)
ok = r.layer_count == 1 and r.output.encode() == src
print("  interpreter:", "%d.%d.%d" % sys.version_info[:3])
print("  decode test:", "ok" if ok else "FAILED")
sys.exit(0 if ok else 1)
PYTEST

# ---- keep android from freezing it --------------------------------------
if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock 2>/dev/null && say "wake lock on"
else
  warn "termux-api not installed: Android may freeze the bot when the screen is off."
  warn "Optional: pkg install -y termux-api, then run termux-wake-lock."
fi

warn "keep the phone on a charger and on wifi; disable battery optimisation for Termux."

say "starting the bot — leave Termux open, Ctrl-C stops it"
exec "$PY" bot.py
