#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PY-DEC Telegram bot — multi-layer Python deobfuscator.

The customer sends a .py/.pyc (or pastes the blob); the bot peels the layers
and sends back the recovered source as a file, with one short line naming the
layers that were removed.

Design notes that matter:

* Decoding never happens in this process. Every job runs in worker.py under a
  separate CPython, with CPU/memory/file-size rlimits and a hard wall-clock
  timeout, so a malformed marshal or a compression bomb can only kill the worker.
* pickle is decoded with a restricted unpickler (no global lookups), so a
  hostile pickle cannot run code on the host.
* marshal is tied to the interpreter version, so the bot keeps a registry of
  interpreters (3.12 and 3.14 by default), reads the magic number of an incoming
  .pyc, and runs that file on the matching interpreter. For blobs with no magic
  number it tries each interpreter until one loads the marshal layer.
* Standard library only: no pip install, runs on CPython 3.12 and 3.14.

Run:  TELEGRAM_BOT_TOKEN=123:abc python3.12 bot.py
"""

import base64
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.join(HERE, "worker.py")

API_ROOT = (os.environ.get("PYDEC_API_ROOT") or "https://api.telegram.org").rstrip("/")

# ------------------------------------------------------------------ settings

def _env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()

MAX_FILE_BYTES = _env_int("PYDEC_MAX_FILE_KB", 512) * 1024
MAX_TEXT_BYTES = _env_int("PYDEC_MAX_TEXT_KB", 512) * 1024
MAX_LAYERS = _env_int("PYDEC_MAX_LAYERS", 200)
MAX_OUTPUT = _env_int("PYDEC_MAX_OUTPUT_KB", 4096) * 1024
WORKER_TIMEOUT = _env_int("PYDEC_TIMEOUT", 20)          # seconds, wall clock
WORKER_CPU = _env_int("PYDEC_CPU_SECONDS", 15)          # seconds, CPU time
WORKER_MEM = _env_int("PYDEC_MEM_MB", 1024) * 1024 * 1024
RATE_COUNT = _env_int("PYDEC_RATE_COUNT", 5)            # requests ...
RATE_WINDOW = _env_int("PYDEC_RATE_WINDOW", 600)        # ... per N seconds
MAX_PARALLEL = _env_int("PYDEC_PARALLEL", 2)
DEFAULT_PY = os.environ.get("PYDEC_DEFAULT_PY", "3.12")
ALLOWED = {x.strip() for x in os.environ.get("PYDEC_ALLOWED_IDS", "").split(",") if x.strip()}
HEALTH_PORT = _env_int("PYDEC_HEALTH_PORT", 0)   # 0 = no health endpoint

# ------------------------------------------------------------------ messages

WELCOME = (
    "أهلين 👋\n"
    "ابعتلي ملف بايثون مشفّر (‎.py أو ‎.pyc) أو الصق الكود، "
    "وبفكّلك الطبقات وبرجّعلك السورس."
)

HELP = (
    "شو بفكّ: base64, base32, zlib, bz2, lzma, marshal, pickle.\n"
    "الحد: ملف لحد {kb} ك.ب، وفكّ لحد {layers} طبقة، ووقت {to} ثانية.\n"
    "عندك {rate} طلبات كل {window} دقيقة.\n"
    "طبقة pickle بتنفك بوضع آمن: ما بينفّذ ولا سطر من الكود."
).format(kb=MAX_FILE_BYTES // 1024, layers=MAX_LAYERS, to=WORKER_TIMEOUT,
         rate=RATE_COUNT, window=RATE_WINDOW // 60)

MSG_TOO_BIG = "الملف كبير كتير (الحد {kb} ك.ب). صغّره وابعتو."
MSG_TOO_BIG_TEXT = "النص طويل كتير (الحد {kb} ك.ب). ابعته كملف."
MSG_BUSY = "مشغول شوي هلق. جرّب بعد دقيقة."
MSG_RATE = "هدّي شوي 😅 كتير طلبات. جرّب بعد {m} دقيقة."
MSG_NO_LAYERS = (
    "هاد الملف ما فيه ولا طبقة مشفّرة. ابعتلي النسخة المشفّرة نفسها.\n"
    "— تشخيص —\n"
    "الحجم: {size} بايت\n"
    "أول {n} بايت (hex): {hexs}\n"
    "أول {n} بايت (escaped): {esc}\n"
    "المحرّك: {core}\n"
    "المفسّرات: {interps}\n"
    "الـworker: {worker}"
)

MSG_ENGINE_FAILED = (
    "الملف وصل سليم، بس المحرّك ما قدر يشتغل على هالجهاز.\n"
    "— تشخيص —\n"
    "{worker}\n"
    "جرّب تشغّل البوت بـ PYDEC_MEM_MB=0 (بيشيل حد الذاكرة عن الـworker)."
)
MSG_EMPTY = "ما وصلني شي. ابعت ملف أو الصق الكود."
MSG_BAD = "ما زبطت. الملف تالف أو الطبقة مش من الأنواع اللي بفكّها."
MSG_TIMEOUT = "فك التشفير طال أكتر من {s} ثانية، فوقّفت."
MSG_NOT_ALLOWED = "هاد البوت مش مفتوح للحسابك."
MSG_UNSUPPORTED = "ابعتلي ملف ‎.py أو ‎.pyc، أو الصق الكود كنص."
MSG_PARTIAL = (
    "فكّيت {n} طبقة ({chain})، بس اللي طلع مش نص مقروء.\n"
    "غالباً الملف معمول على إصدار بايثون غير {vers}."
)
MSG_BOMB = "الطبقة بتنفخ كتير (قنبلة ضغط). ما فكّيتها حفاظاً على السيرفر."

# ------------------------------------------------------------------ telegram

class TelegramError(Exception):
    pass


def _http(url, data=None, headers=None, timeout=60):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def api(method, params=None, files=None, timeout=60, retries=3):
    """Call a Bot API method. Retries on 429 and on network errors."""
    url = "%s/bot%s/%s" % (API_ROOT, TOKEN, method)
    for attempt in range(retries):
        try:
            if files:
                body, ctype = _multipart(params or {}, files)
                raw = _http(url, body, {"Content-Type": ctype}, timeout)
            else:
                body = urllib.parse.urlencode(params or {}).encode()
                raw = _http(url, body, {"Content-Type": "application/x-www-form-urlencoded"}, timeout)
            payload = json.loads(raw.decode("utf-8", "replace"))
            if payload.get("ok"):
                return payload.get("result")
            raise TelegramError(payload.get("description") or "api error")
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read().decode("utf-8", "replace"))
            except Exception:
                payload = {}
            if payload.get("error_code") == 429:
                wait = int((payload.get("parameters") or {}).get("retry_after", 3))
                log("rate limited by telegram, sleeping %ss" % wait)
                time.sleep(min(wait, 30))
                continue
            if attempt == retries - 1:
                raise TelegramError(payload.get("description") or str(e))
            time.sleep(1 + attempt)
        except Exception as e:
            if attempt == retries - 1:
                raise TelegramError(str(e))
            time.sleep(1 + attempt)
    raise TelegramError("giving up")


def _multipart(fields, files):
    boundary = "----pydec%s" % uuid.uuid4().hex
    out = bytearray()
    for k, v in fields.items():
        out += ("--%s\r\n" % boundary).encode()
        out += ('Content-Disposition: form-data; name="%s"\r\n\r\n' % k).encode()
        out += str(v).encode("utf-8") + b"\r\n"
    for k, (filename, blob, ctype) in files.items():
        out += ("--%s\r\n" % boundary).encode()
        out += ('Content-Disposition: form-data; name="%s"; filename="%s"\r\n' % (k, filename)).encode()
        out += ("Content-Type: %s\r\n\r\n" % ctype).encode()
        out += blob + b"\r\n"
    out += ("--%s--\r\n" % boundary).encode()
    return bytes(out), "multipart/form-data; boundary=%s" % boundary


def send_text(chat_id, text, reply_to=None):
    params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    if reply_to:
        params["reply_to_message_id"] = reply_to
    return api("sendMessage", params)


def send_doc(chat_id, filename, blob, caption, reply_to=None):
    params = {"chat_id": chat_id, "caption": caption[:1024]}
    if reply_to:
        params["reply_to_message_id"] = reply_to
    return api("sendDocument", params,
               {"document": (filename, blob, "text/plain; charset=utf-8")}, timeout=120)


def download_file(file_id):
    info = api("getFile", {"file_id": file_id})
    path = info["file_path"]
    url = "%s/file/bot%s/%s" % (API_ROOT, TOKEN, path)
    return _http(url, timeout=120)

# ------------------------------------------------------------------ interpreters

class Interp(object):
    def __init__(self, path, version, magic):
        self.path = path
        self.version = version      # "3.12.16"
        self.short = ".".join(version.split(".")[:2])
        self.magic = magic          # 4 raw bytes

    def __repr__(self):
        return "<Interp %s %s>" % (self.short, self.path)


PROBE = ("import json,sys,importlib.util as u;"
         "print(json.dumps({'v':'%d.%d.%d'%sys.version_info[:3],"
         "'m':u.MAGIC_NUMBER.hex()}))")


def _candidates():
    """Every interpreter path worth probing, explicit config first."""
    out = []
    for var in ("PYDEC_PY311", "PYDEC_PY312", "PYDEC_PY314", "PYDEC_PYTHONS"):
        for part in (os.environ.get(var) or "").split(":"):
            if part.strip():
                out.append(part.strip())
    for ver in ("3.12", "3.14", "3.13", "3.11"):
        for name in ("python%s" % ver, "python%s" % ver.replace(".", "")):
            found = shutil.which(name)
            if found:
                out.append(found)
    # the interpreter running this file, as a last resort
    out.append(sys.executable)

    # uv-managed standalone builds
    uv_root = os.path.expanduser("~/.local/share/uv/python")
    if os.path.isdir(uv_root):
        for entry in sorted(os.listdir(uv_root)):
            for ver in ("3.12", "3.14", "3.13", "3.11"):
                if entry.startswith("cpython-%s" % ver):
                    p = os.path.join(uv_root, entry, "bin", "python%s" % ver)
                    if os.path.exists(p):
                        out.append(p)
    # interpreters unpacked inside the app directory (e.g. by a build step)
    for base in (os.environ.get("PYDEC_PY_DIR"), os.path.join(HERE, ".python"),
                 os.path.join(os.getcwd(), ".python")):
        if not base or not os.path.isdir(base):
            continue
        for entry in sorted(os.listdir(base)):
            bindir = os.path.join(base, entry, "bin")
            if not os.path.isdir(bindir):
                continue
            for name in sorted(os.listdir(bindir)):
                if name.startswith("python3."):
                    out.append(os.path.join(bindir, name))

    seen, uniq = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def discover_interpreters():
    found = {}
    for path in _candidates():
        try:
            raw = subprocess.run([path, "-c", PROBE], capture_output=True, timeout=15)
            if raw.returncode != 0:
                continue
            info = json.loads(raw.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except Exception:
            continue
        interp = Interp(path, info["v"], bytes.fromhex(info["m"]))
        found.setdefault(interp.short, interp)
    return [found[k] for k in sorted(found)]


INTERPS = []
PRIMARY = None
AVAILABLE = "3.12 / 3.14"

# ------------------------------------------------------------------ decode job

class WorkerError(Exception):
    pass


def run_worker(interp, data, strip=0, mem_bytes=None):
    job = {
        "data": base64.b64encode(data).decode("ascii"),
        "max_layers": MAX_LAYERS,
        "max_output": MAX_OUTPUT,
        "strip": strip,
        "cpu_seconds": WORKER_CPU,
        "mem_bytes": WORKER_MEM if mem_bytes is None else mem_bytes,
    }
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "PYTHONPATH": HERE,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "LANG": "C.UTF-8",
    }
    proc = subprocess.Popen(
        [interp.path, "-I", WORKER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=HERE, env=env, start_new_session=True,
    )
    try:
        out, err = proc.communicate(json.dumps(job).encode(), timeout=WORKER_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass
        proc.communicate()
        raise WorkerError("timeout")
    if proc.returncode != 0:
        raise WorkerError("crash: %s" % (err.decode("utf-8", "replace").strip()[-300:] or proc.returncode))
    try:
        return json.loads(out.decode("utf-8", "replace").strip().splitlines()[-1])
    except Exception:
        raise WorkerError("bad worker output")


def core_version():
    """Which pydec_core.py this bot is actually running (diagnostics)."""
    try:
        import pydec_core
        return getattr(pydec_core, "CORE_VERSION", "قديم (بلا رقم)")
    except Exception as e:
        return "ما بينقرا: %s" % e


def head_report(data, n=60):
    """Size + first n bytes of whatever actually reached the bot."""
    head = bytes(data[:n])
    return {
        "size": len(data),
        "n": len(head),
        "hexs": " ".join("%02x" % b for b in head),
        "esc": repr(head),
        "core": core_version(),
        "interps": AVAILABLE,
    }


_ATTEMPTS = threading.local()


def attempts_summary():
    """One short line per interpreter: what the worker did on the last job."""
    rows = getattr(_ATTEMPTS, "rows", None) or []
    return " · ".join(rows) if rows else "ما جرّبت ولا مفسّر"


def all_workers_failed():
    return bool(getattr(_ATTEMPTS, "all_failed", False))


def _worker_once(interp, data, strip):
    """Run one interpreter, retrying once without the address-space cap.

    On Android/Termux RLIMIT_AS can kill CPython before it prints anything, so a
    crash with no output is retried with mem_bytes=0 instead of being reported as
    "no layers".
    """
    try:
        return run_worker(interp, data, strip), None
    except WorkerError as e:
        msg = str(e)
        if "crash" in msg and WORKER_MEM > 0:
            try:
                return run_worker(interp, data, strip, mem_bytes=0), None
            except WorkerError as e2:
                return None, "%s | retry: %s" % (msg, e2)
        return None, msg


def decode_bytes(data):
    """Decode with the right interpreter. Returns (result_dict, interp) or None.

    A result that only peeled part of the chain and ended in binary is *not*
    accepted while another interpreter might finish the job: marshal is
    version-locked, so 3.12 happily returns the raw 3.11 blob as "text". Every
    interpreter is tried and the one with the most layers wins; a disassembly
    ends the search at once.
    """
    head = data[:4]
    by_magic = [i for i in INTERPS if i.magic == head]

    order = []
    if by_magic:
        order = [(by_magic[0], 16)]           # .pyc: header is 16 bytes (3.7+)
    else:
        for i in INTERPS:
            if i is not PRIMARY:
                order.append((i, 0))
        if PRIMARY:
            order.insert(0, (PRIMARY, 0))

    _ATTEMPTS.rows = []
    _ATTEMPTS.all_failed = False
    errors = []
    best = None
    partial = None
    for interp, strip in order:
        res, err = _worker_once(interp, data, strip)
        if err:
            errors.append(err)
            _ATTEMPTS.rows.append("%s ✘ %s" % (interp.short, err[:90]))
            continue
        if not res.get("ok"):
            if res.get("error") == "too_large":
                _ATTEMPTS.rows.append("%s: الملف كبير" % interp.short)
                return {"ok": False, "error": "too_large"}, interp
            errors.append(str(res.get("error")))
            _ATTEMPTS.rows.append("%s ✘ %s" % (interp.short, res.get("error")))
            continue
        n = len(res.get("layers") or [])
        _ATTEMPTS.rows.append("%s: %d %s%s" % (
            interp.short, n, "طبقة" if n == 1 else "طبقات",
            " (ناتج غير مقروء)" if n and not res.get("readable", True) else ""))
        if n and res.get("readable", True):
            if res.get("kind") == "disassembly":
                return res, interp           # best possible: stop here
            if best is None or n > len(best[0].get("layers") or []):
                best = (res, interp)
            continue
        if n and partial is None:
            partial = (res, interp)          # peeled layers, unreadable tail
    if best:
        return best
    if partial:
        return partial
    if errors and all(e == "timeout" for e in errors):
        raise WorkerError("timeout")
    _ATTEMPTS.all_failed = bool(errors) and len(errors) == len(order)
    return None, None

# ------------------------------------------------------------------ rate limit

class Limiter(object):
    def __init__(self, count, window):
        self.count = count
        self.window = window
        self.hits = {}
        self.lock = threading.Lock()

    def allow(self, key):
        now = time.time()
        with self.lock:
            q = [t for t in self.hits.get(key, []) if now - t < self.window]
            if len(q) >= self.count:
                wait = int((self.window - (now - q[0])) // 60) + 1
                self.hits[key] = q
                return False, wait
            q.append(now)
            self.hits[key] = q
            return True, 0


LIMITER = Limiter(RATE_COUNT, RATE_WINDOW)
SLOTS = threading.BoundedSemaphore(MAX_PARALLEL)

# ------------------------------------------------------------------ handlers

def log(msg):
    sys.stderr.write("[pydec] %s\n" % msg)
    sys.stderr.flush()


def _caption(res, interp):
    layers = res["layers"]
    if len(layers) > 1 and len(set(layers)) == 1:
        chain = "%s ×%d" % (layers[0], len(layers))     # loader inside a loader
    else:
        chain = " → ".join(layers)
    if len(chain) > 240:
        chain = chain[:237] + "..."
    n = len(res["layers"])
    head = "✅ انشالت %d %s:\n%s" % (n, "طبقة" if n == 1 else "طبقات", chain)
    if res.get("template"):
        head += "\nالقالب: %s" % res["template"]
    return head + "\n(بايثون %s)" % interp.short


def handle_payload(chat_id, data, reply_to, filename_hint="decoded.py"):
    try:
        found, interp = decode_bytes(data)
    except WorkerError as e:
        if str(e) == "timeout":
            send_text(chat_id, MSG_TIMEOUT.format(s=WORKER_TIMEOUT), reply_to)
        else:
            log("worker error: %s" % e)
            send_text(chat_id, MSG_BAD, reply_to)
        return

    if found is None:
        detail = attempts_summary()
        if all_workers_failed():
            log("worker failed on every interpreter: %s" % detail)
            send_text(chat_id, MSG_ENGINE_FAILED.format(worker=detail), reply_to)
            return
        diag = head_report(data)
        diag["worker"] = detail
        log("no layers: size=%d core=%s interps=%s worker=[%s] hex=%s"
            % (diag["size"], diag["core"], diag["interps"], detail, diag["hexs"]))
        send_text(chat_id, MSG_NO_LAYERS.format(**diag), reply_to)
        return
    if not found.get("readable", True):
        chain = " → ".join(found["layers"])[:200]
        send_text(chat_id, MSG_PARTIAL.format(n=len(found["layers"]), chain=chain, vers=AVAILABLE),
                  reply_to)
        return
    if not found.get("ok"):
        if found.get("error") == "too_large":
            send_text(chat_id, MSG_BOMB, reply_to)
        else:
            send_text(chat_id, MSG_BAD, reply_to)
        return

    log("decoded: %d bytes -> %d layers (%s, %s) via python %s"
        % (len(data), len(found["layers"]), found.get("kind"), found.get("reason"),
           interp.short))
    blob = base64.b64decode(found["output"])
    name = "decoded_disasm.txt" if found["kind"] == "disassembly" else filename_hint
    if not name.endswith((".py", ".txt")):
        name += ".py"
    send_doc(chat_id, name, blob, _caption(found, interp), reply_to)


def on_message(msg):
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return
    user_id = str((msg.get("from") or {}).get("id", ""))
    if ALLOWED and user_id not in ALLOWED:
        send_text(chat_id, MSG_NOT_ALLOWED)
        return

    text = (msg.get("text") or "").strip()
    doc = msg.get("document")

    if text.startswith("/"):
        cmd = text.split()[0].lower()
        if cmd in ("/start", "/help"):
            send_text(chat_id, WELCOME + "\n\n" + HELP)
        else:
            send_text(chat_id, WELCOME)
        return

    ok, wait = LIMITER.allow(user_id)
    if not ok:
        send_text(chat_id, MSG_RATE.format(m=wait))
        return

    if doc:
        size = int(doc.get("file_size") or 0)
        if size > MAX_FILE_BYTES:
            send_text(chat_id, MSG_TOO_BIG.format(kb=MAX_FILE_BYTES // 1024))
            return
        if not SLOTS.acquire(timeout=5):
            send_text(chat_id, MSG_BUSY)
            return
        try:
            data = download_file(doc["file_id"])
            if len(data) > MAX_FILE_BYTES:
                send_text(chat_id, MSG_TOO_BIG.format(kb=MAX_FILE_BYTES // 1024))
                return
            name = doc.get("file_name") or "payload.py"
            out_name = "decoded.py"
            if name.lower().endswith(".pyc"):
                out_name = "decoded_disasm.txt"
            handle_payload(chat_id, data, msg.get("message_id"), out_name)
        except TelegramError as e:
            log("download failed: %s" % e)
            send_text(chat_id, MSG_BAD)
        finally:
            SLOTS.release()
        return

    if text:
        blob = text.encode("utf-8")
        if len(blob) > MAX_TEXT_BYTES:
            send_text(chat_id, MSG_TOO_BIG_TEXT.format(kb=MAX_TEXT_BYTES // 1024))
            return
        if len(blob) < 24:
            send_text(chat_id, MSG_EMPTY)
            return
        if not SLOTS.acquire(timeout=5):
            send_text(chat_id, MSG_BUSY)
            return
        try:
            handle_payload(chat_id, blob, msg.get("message_id"))
        finally:
            SLOTS.release()
        return

    send_text(chat_id, MSG_UNSUPPORTED)

# ------------------------------------------------------------------ main loop

def poll_forever():
    offset = None
    log("polling; interpreters: %s" % ", ".join("%s@%s" % (i.short, i.path) for i in INTERPS))
    while True:
        params = {"timeout": 30, "allowed_updates": json.dumps(["message"])}
        if offset is not None:
            params["offset"] = offset
        try:
            updates = api("getUpdates", params, timeout=60)
        except TelegramError as e:
            log("getUpdates failed: %s" % e)
            time.sleep(3)
            continue

        for upd in updates or []:
            offset = upd["update_id"] + 1
            msg = upd.get("message")
            if not msg:
                continue
            t = threading.Thread(target=_safe_handle, args=(msg,), daemon=True)
            t.start()


def _safe_handle(msg):
    try:
        on_message(msg)
    except Exception as e:
        log("handler error: %r" % (e,))
        try:
            chat_id = (msg.get("chat") or {}).get("id")
            if chat_id:
                send_text(chat_id, MSG_BAD)
        except Exception:
            pass


def start_health_server():
    """Optional plain HTTP health endpoint, for hosts that want a port to probe."""
    if not HEALTH_PORT:
        return
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("0.0.0.0", HEALTH_PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log("health endpoint on :%d" % HEALTH_PORT)


def main():
    global INTERPS, PRIMARY, AVAILABLE
    if not TOKEN:
        log("TELEGRAM_BOT_TOKEN is not set")
        return 2
    INTERPS = discover_interpreters()
    if not INTERPS:
        log("no usable interpreter found (need python3.12 and/or python3.14)")
        return 2
    PRIMARY = next((i for i in INTERPS if i.short == DEFAULT_PY), INTERPS[0])
    AVAILABLE = " / ".join(i.short for i in INTERPS)
    log("primary interpreter: %s" % PRIMARY.path)
    start_health_server()
    try:
        me = api("getMe")
        log("bot is @%s" % me.get("username"))
    except TelegramError as e:
        log("getMe failed (bad token?): %s" % e)
        return 2
    try:
        poll_forever()
    except KeyboardInterrupt:
        log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
