#!/usr/bin/env bash
# PY-DEC بوت تيليغرام — مثبّت بضغطة وحدة (أندرويد/تيرمكس، أو لينكس).
#
#   curl -sL https://raw.githubusercontent.com/ddfmotor3/pydec-bot/main/install.sh | bash
#
# أو نزّل الملف وشغّلو:  bash install.sh
#
# بيعمل كل شي من الصفر: بينزّل الريبو، بيثبّت بايثون (وعلى تيرمكس كمان ٣.١١
# و٣.١٢ من TUR)، بياخد التوكن منك مرة وحدة، وبعدها بيشغّل البوت.
# إذا شغّلتو تاني: بيحدّث الملفات، بيحافظ على .env، وبيعيد تشغيل البوت.
#
# متغيّرات للاختبار بس: PYDEC_SKIP_RUN=1 (ما يشغّل البوت)، PYDEC_API_ROOT.

set -u

TOKEN_ARG="${1:-}"     # bash install.sh <token>  (اختياري)

REPO="ddfmotor3/pydec-bot"
BRANCH="main"
ZIP_URL="https://codeload.github.com/$REPO/zip/refs/heads/$BRANCH"
DEST="$HOME/pydec-bot"
TTY="/dev/tty"

say()  { printf '\033[1;36m▸\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m✘\033[0m %s\n' "$*" >&2; exit 1; }

# الستدن هو السكربت نفسه لما يشتغل بـcurl | bash، فالأسئلة لازم تقرا من الطرفية
has_tty() { ( exec <"$TTY" ) 2>/dev/null; }

ask() {
  ASK_REPLY=""
  has_tty || return 0
  printf '%s' "$1" >&2
  ASK_REPLY="$( ( IFS= read -r line <"$TTY"; printf '%s' "$line" ) 2>/dev/null )" || ASK_REPLY=""
}

is_termux() {
  [ -n "${TERMUX_VERSION:-}" ] && return 0
  case "${PREFIX:-}" in *com.termux*) return 0 ;; esac
  [ -d /data/data/com.termux ] && return 0
  return 1
}

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  command -v sudo >/dev/null 2>&1 && SUDO="sudo"
fi

# ---------------------------------------------------------------- ١. الأدوات
install_tools() {
  if is_termux; then
    say "تثبيت الأدوات الأساسية (python, unzip, curl)"
    pkg install -y python unzip curl >/dev/null 2>&1 \
      || pkg install -y python unzip curl \
      || die "ما زبط pkg install — جرّب: pkg update && pkg install -y python unzip curl"
  else
    if command -v python3 >/dev/null 2>&1 && command -v unzip >/dev/null 2>&1 \
       && { command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1; }; then
      say "الأدوات موجودة (python3, unzip, curl/wget)"
      return 0
    fi
    say "تثبيت الأدوات الأساسية (python3, unzip, curl)"
    if command -v apt-get >/dev/null 2>&1; then
      $SUDO apt-get update -qq >/dev/null 2>&1 || true
      $SUDO apt-get install -y -qq python3 unzip curl ca-certificates >/dev/null 2>&1 || true
    elif command -v dnf >/dev/null 2>&1; then
      $SUDO dnf install -y -q python3 unzip curl >/dev/null 2>&1 || true
    elif command -v yum >/dev/null 2>&1; then
      $SUDO yum install -y -q python3 unzip curl >/dev/null 2>&1 || true
    elif command -v apk >/dev/null 2>&1; then
      $SUDO apk add --no-cache python3 unzip curl >/dev/null 2>&1 || true
    elif command -v pacman >/dev/null 2>&1; then
      $SUDO pacman -Sy --noconfirm --needed python unzip curl >/dev/null 2>&1 || true
    else
      warn "ما عرفت مدير الحزم — بدّك تثبّت python3 وunzip وcurl بإيدك"
    fi
    command -v python3 >/dev/null 2>&1 || die "بايثون مش موجود. ثبّتو وبعدين شغّل الملف تاني."
  fi
}

# ---------------------------------------------------------------- ٢. الملفات
fetch_repo() {
  HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || pwd)"
  if [ -f "$HERE/bot.py" ] && [ -f "$HERE/pydec_core.py" ]; then
    SRC="$HERE"
    say "عم نستخدم الملفات اللي جانب السكربت: $SRC"
    return 0
  fi

  TMP="$(mktemp -d)"
  ZIP="$TMP/pydec.zip"
  say "تنزيل الريبو من GitHub"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$ZIP_URL" -o "$ZIP" || die "ما نزل الزيب. جرّب: curl -fsSL $ZIP_URL -o pydec.zip"
  else
    wget -q "$ZIP_URL" -O "$ZIP" || die "ما نزل الزيب (wget)"
  fi
  command -v unzip >/dev/null 2>&1 || die "unzip مش موجود — ثبّتو وشغّل الملف تاني"
  unzip -q -o "$ZIP" -d "$TMP" || die "الزيب تالف"
  SRC="$(find "$TMP" -maxdepth 1 -type d -name 'pydec-bot-*' | head -1)"
  [ -n "$SRC" ] && [ -f "$SRC/bot.py" ] || die "ما لقيت الملفات جوا الزيب"
  say "انفك الزيب"
}

# بينسخ الملفات على ~/pydec-bot بدون ما يلمس .env
place_files() {
  [ -f "$SRC/bot.py" ] || die "ما لقيت bot.py بـ$SRC"
  # ننسخ لمرحلة أول، هيك إذا السكربت عم يشتغل من نفس المجلد ما بيمسح حالو
  STAGE="$(mktemp -d)"
  for item in "$SRC"/* "$SRC"/.[!.]*; do
    [ -e "$item" ] || continue
    base="$(basename "$item")"
    case "$base" in
      .env|.git|.github|__pycache__|.bot.pid) continue ;;
    esac
    cp -R "$item" "$STAGE/$base" || die "ما قدرت أنسخ $base"
  done
  [ -f "$STAGE/bot.py" ] || die "النسخ ما زبط"

  mkdir -p "$DEST" || die "ما قدرت أعمل $DEST"
  KEEP=""
  if [ -f "$DEST/.env" ]; then
    KEEP="$(mktemp)"
    cp "$DEST/.env" "$KEEP"
  fi
  for item in "$STAGE"/* "$STAGE"/.[!.]*; do
    [ -e "$item" ] || continue
    base="$(basename "$item")"
    rm -rf "$DEST/$base"
    mv "$item" "$DEST/$base" || die "ما قدرت أحط $base"
  done
  rm -rf "$STAGE"
  if [ -n "$KEEP" ]; then
    cp "$KEEP" "$DEST/.env" && chmod 600 "$DEST/.env"
    rm -f "$KEEP"
    say "الـ.env القديم محفوظ متل ما هو"
  fi
  for f in bot.py pydec_core.py worker.py; do
    [ -f "$DEST/$f" ] || die "$f مش موجود بـ$DEST"
  done
  say "الملفات بـ$DEST"
}

# ---------------------------------------------------------------- ٣. بايثون
have() { command -v "$1" >/dev/null 2>&1; }

install_interpreters() {
  if is_termux; then
    if have python3.11 && have python3.12; then
      say "بايثون ٣.١١ و٣.١٢ موجودين"
    else
      say "تثبيت ٣.١١ و٣.١٢ من TUR (اختياري، بياخد شوي)"
      pkg install -y tur-repo >/dev/null 2>&1 || true
      pkg install -y python3.11 python3.12 >/dev/null 2>&1 || true
      if have python3.11 || have python3.12; then
        say "انركّبوا:$(have python3.11 && printf ' 3.11'; have python3.12 && printf ' 3.12')"
      else
        warn "ما زبط تركيب ٣.١١/٣.١٢ — البوت بيمشي على اللي موجود،"
        warn "وبيقول بصراحة إذا الطبقة من إصدار بايثون ناقص"
      fi
    fi
  else
    missing=""
    for v in 3.11 3.12; do have "python$v" || missing="$missing $v"; done
    if [ -n "$missing" ]; then
      if have uv; then
        say "تثبيت بايثون$missing بـuv"
        uv python install $missing >/dev/null 2>&1 || warn "uv ما زبط"
      elif have python3.12 && have python3.11; then
        :
      else
        warn "بايثون$missing مش موجود. إذا بدك فكّ marshal من ٣.١١ و٣.١٢، ثبّتهم"
        warn "(مثال: apt install python3.11 python3.12، أو uv python install 3.11 3.12)"
      fi
    fi
  fi
}

pick_python() {
  for c in python3 python; do
    if have "$c"; then
      PY="$(command -v "$c")"
      break
    fi
  done
  [ -n "${PY:-}" ] || die "ما لقيت بايثون"
  VER="$("$PY" -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])' 2>/dev/null || echo "?")"
  "$PY" -c 'import sys;sys.exit(0 if sys.version_info>=(3,9) else 1)' \
    || die "بدنا بايثون ٣.٩ أو أحدث (الموجود $VER)"
  say "بايثون $VER"
}

# ---------------------------------------------------------------- ٤. التوكن
env_token() {
  [ -f "$DEST/.env" ] || return 0
  sed -n 's/^TELEGRAM_BOT_TOKEN=//p' "$DEST/.env" 2>/dev/null | head -1 | tr -d '\r'
}

load_env() {
  [ -f "$DEST/.env" ] || return 0
  set -a
  # shellcheck disable=SC1090
  . "$DEST/.env" >/dev/null 2>&1 || true
  set +a
}

# المكان الوحيد اللي بيتأكد من التوكن: القيمة المحفوظة بالـ.env، ولازم تكون
# مش فاضية وبشكل توكن صحيح. كل الفحوصات بالسكربت بتمرق من هون.
token_ok() {
  case "$(env_token)" in
    [0-9]*:[A-Za-z0-9_-]*) return 0 ;;
  esac
  return 1
}

# التوكن بتيجي من: الوسيط الأول، أو متغيّر TELEGRAM_BOT_TOKEN، أو سؤال، أو .env
# التوكن بتيجي من: الوسيط الأول، أو متغيّر TELEGRAM_BOT_TOKEN، أو سؤال، أو .env
# وكل مرة بتنحفظ بالـ.env — حتى لو جت من متغيّر، مشان تشتغل المرة الجاية بلا سؤال
write_env() {
  if token_ok; then
    say "التوكن محفوظ من قبل — ما في داعي تدخلو"
    return 0
  fi
  TOKEN=""

  if [ -n "${TOKEN_ARG:-}" ]; then
    TOKEN="$TOKEN_ARG"
  elif [ -n "${TELEGRAM_BOT_TOKEN:-}" ]; then
    TOKEN="$TELEGRAM_BOT_TOKEN"
  else
    ask "الصق توكن BotFather وبعدين Enter: "
    TOKEN="$ASK_REPLY"
  fi

  if [ -z "$TOKEN" ]; then
    printf '\n' >&2
    printf '\033[1;31m✘\033[0m ما وصلني توكن، وما بشغّل البوت بلا توكن.\n' >&2
    printf '\n' >&2
    printf 'الطريق اللي بيشتغل دايماً (على تيرمكس أو غيره):\n' >&2
    printf '  curl -sLO https://raw.githubusercontent.com/ddfmotor3/pydec-bot/main/install.sh\n' >&2
    printf '  bash install.sh\n' >&2
    printf '\nأو بمرة وحدة بدون سؤال:\n' >&2
    printf '  curl -sLO https://raw.githubusercontent.com/ddfmotor3/pydec-bot/main/install.sh\n' >&2
    printf "  TELEGRAM_BOT_TOKEN='التوكن-تبعك' bash install.sh\n" >&2
    printf '\n(التوكن من @BotFather، شغلو متل 123456789:AA...) \n' >&2
    exit 1
  fi

  case "$TOKEN" in
    [0-9]*:[A-Za-z0-9_-]*) : ;;
    *) die "شكل التوكن غلط — لازم يكون رقم:حروف (من @BotFather)، بلا مسافات ولا علامات تنصيص" ;;
  esac

  [ -f "$DEST/.env" ] || cp "$DEST/.env.example" "$DEST/.env" 2>/dev/null || : > "$DEST/.env"
  if grep -q '^TELEGRAM_BOT_TOKEN=' "$DEST/.env"; then
    sed -i "s|^TELEGRAM_BOT_TOKEN=.*|TELEGRAM_BOT_TOKEN=$TOKEN|" "$DEST/.env"
  else
    printf 'TELEGRAM_BOT_TOKEN=%s\n' "$TOKEN" >> "$DEST/.env"
  fi
  chmod 600 "$DEST/.env"
  unset TOKEN TOKEN_ARG
  say "التوكن انحفظ بـ$DEST/.env (صلاحية ٦٠٠)"

  case "$(env_token)" in
    [0-9]*:[A-Za-z0-9_-]*) : ;;
    *) die "انحفظ التوكن بس ما انقرا من .env — شيّك الملف: $DEST/.env" ;;
  esac
}

# مسارات المفسّرات بتتحفظ بالـ.env وبينعملها export، مشان الـworker يلاقيها
write_interpreter_paths() {
  [ -f "$DEST/.env" ] || return 0
  found_any=""
  for v in 3.11 3.12 3.14; do
    p="$(command -v "python$v" 2>/dev/null || true)"
    [ -n "$p" ] || continue
    key="PYDEC_PY${v/./}"
    if grep -q "^$key=" "$DEST/.env"; then
      sed -i "s|^$key=.*|$key=$p|" "$DEST/.env"
    else
      printf '%s=%s\n' "$key" "$p" >> "$DEST/.env"
    fi
    export "$key=$p"
    found_any="$found_any $v"
  done
  if [ -n "$found_any" ]; then
    say "مسارات المفسّرات انحفظت بالـ.env:$found_any"
  else
    warn "ما لقيت python3.11/3.12/3.14 على PATH — البوت بيدوّر لحاله وقت الإقلاع"
  fi
}

# ---------------------------------------------------------------- ٥. اختبار
self_test() {
  load_env
  token_ok || die "ما في توكن بالـ.env — ما بشغّل البوت بلا توكن"
  say "فحص سريع"
  ( cd "$DEST" && "$PY" -m py_compile bot.py pydec_core.py worker.py ) \
    || die "في ملف بايثون ما بينقرا"
  ( cd "$DEST" && "$PY" - <<'PY'
import base64, sys, zlib
sys.path.insert(0, ".")
import pydec_core
src = b"print('ok')\n"
r = pydec_core.decode_chain(base64.b64encode(zlib.compress(src)))
assert r.layer_count == 1 and r.output.encode() == src, "decode failed"
print("  فكّ التجربة: تمام · المحرّك:", pydec_core.CORE_VERSION)
PY
  ) || die "فكّ التجربة فشل"
  found=""
  for v in 3.11 3.12 3.13 3.14; do have "python$v" && found="$found $v"; done
  say "المفسّرات على الجهاز:${found:- (بس الأساسي)}"
}

# ---------------------------------------------------------------- ٦. التشغيل
stop_old() {
  PIDFILE="$DEST/.bot.pid"
  if [ -f "$PIDFILE" ]; then
    old="$(cat "$PIDFILE" 2>/dev/null || echo "")"
    if [ -n "$old" ] && kill -0 "$old" 2>/dev/null; then
      say "في نسخة شغالة (pid $old) — بوقفها وبشغّل الجديدة"
      kill "$old" 2>/dev/null || true
      for _ in 1 2 3 4 5 6 7 8 9 10; do
        kill -0 "$old" 2>/dev/null || break
        sleep 0.5
      done
      kill -9 "$old" 2>/dev/null || true
    fi
    rm -f "$PIDFILE"
  fi
}

start_bot() {
  if have termux-wake-lock; then
    termux-wake-lock >/dev/null 2>&1 && say "wake-lock شغّال" || warn "termux-wake-lock ما زبط"
  elif is_termux; then
    warn "termux-api مش مركّب، فالأندرويد ممكن يجمّد البوت لما تنطفي الشاشة."
    warn "اختياري: pkg install -y termux-api"
  fi
  if is_termux; then
    warn "خلي التلفون عالشاحن وعلى الواي فاي، ووقّف battery optimization عن Termux."
  fi
  say "بشغّل البوت — سكّر Termux بينطفي، وCtrl-C بيوقّفو"
  load_env
  token_ok || die "ما في توكن — البوت ما بينشغّل بلا توكن. شغّل: TELEGRAM_BOT_TOKEN='...' bash install.sh"
  export TELEGRAM_BOT_TOKEN
  cd "$DEST" || die "ما قدرت أدخل $DEST"
  echo "$$" > "$DEST/.bot.pid"
  exec "$PY" bot.py
}

# ---------------------------------------------------------------- main
install_tools
fetch_repo
place_files
install_interpreters
pick_python
write_env
write_interpreter_paths
self_test
if [ "${PYDEC_SKIP_RUN:-0}" = "1" ]; then
  say "خلص كل شي (PYDEC_SKIP_RUN=1 فما شغّلت البوت)"
  exit 0
fi
stop_old
start_bot
