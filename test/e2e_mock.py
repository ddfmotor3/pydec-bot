#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
End-to-end test against a fake Telegram API.

Starts a local HTTP server that speaks just enough of the Bot API, runs bot.py
against it with three queued updates (an encrypted .py file, the same blob as
pasted text, and a plain unobfuscated file), and checks what the bot sends back.

    python3.12 test/e2e_mock.py
"""

import base64
import email.parser
import json
import os
import subprocess
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

SRC = "print('e2e from pydec')\n"
BLOB = base64.b64encode(zlib.compress(SRC.encode()))          # 1 layer
PLAIN = b"print('nothing obfuscated here')\n"                  # 0 layers

TOKEN = "123456:TESTTOKEN"
sent = {"docs": [], "texts": []}
done = threading.Event()
lock = threading.Lock()


def _multipart_parts(ctype, body):
    head = ("Content-Type: %s\r\nMIME-Version: 1.0\r\n\r\n" % ctype).encode()
    msg = email.parser.BytesParser().parsebytes(head + body)
    out = {}
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True) or b""
        out[name] = (part.get_filename(), payload)
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, obj):
        raw = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n)

    def do_GET(self):
        if self.path.startswith("/file/"):
            self.send_response(200)
            self.send_header("Content-Length", str(len(BLOB_FILE)))
            self.end_headers()
            self.wfile.write(BLOB_FILE)
            return
        self._send({"ok": False, "description": "nope"})

    def do_POST(self):
        method = self.path.rsplit("/", 1)[-1]
        body = self._body()

        if method == "getMe":
            return self._send({"ok": True, "result": {"id": 1, "is_bot": True,
                                                      "first_name": "pydec", "username": "pydec_test_bot"}})
        if method == "getUpdates":
            with lock:
                updates, pending = PENDING["updates"], PENDING["sent"]
                PENDING["updates"] = []
                PENDING["sent"] = True
            if not pending:
                time.sleep(1.0)
            return self._send({"ok": True, "result": updates})
        if method == "getFile":
            return self._send({"ok": True, "result": {"file_id": "F1", "file_path": "documents/payload.py"}})
        if method in ("sendMessage", "sendDocument"):
            ctype = self.headers.get("Content-Type", "")
            if ctype.startswith("multipart/form-data"):
                parts = _multipart_parts(ctype, body)
                caption = parts.get("caption", (None, b""))[1].decode("utf-8", "replace")
                doc = parts.get("document", (None, b""))
                with lock:
                    sent["docs"].append({"filename": doc[0], "bytes": doc[1], "caption": caption})
            else:
                import urllib.parse
                fields = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
                with lock:
                    sent["texts"].append(fields.get("text", [""])[0])
            if len(sent["docs"]) >= 2 and sent["texts"]:
                done.set()
            return self._send({"ok": True, "result": {"message_id": 99}})
        self._send({"ok": False, "description": "unknown method %s" % method})


PENDING = {"updates": [], "sent": False}
BLOB_FILE = BLOB


def _msg(update_id, chat_id, **extra):
    m = {"message_id": update_id, "date": int(time.time()),
         "chat": {"id": chat_id, "type": "private"},
         "from": {"id": chat_id, "is_bot": False, "first_name": "Tester"}}
    m.update(extra)
    return {"update_id": update_id, "message": m}


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    PENDING["updates"] = [
        _msg(1, 555, document={"file_id": "F1", "file_name": "payload.py", "file_size": len(BLOB)}),
        _msg(2, 556, text=BLOB.decode()),
        _msg(3, 557, text=PLAIN.decode()),
    ]

    env = dict(os.environ)
    env.update({
        "TELEGRAM_BOT_TOKEN": TOKEN,
        "PYDEC_API_ROOT": "http://127.0.0.1:%d" % port,
        "PYDEC_RATE_COUNT": "50",
        "PYDEC_PARALLEL": "4",
    })
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "bot.py")],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        ok = done.wait(timeout=60)
        time.sleep(0.5)
    finally:
        proc.terminate()
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
    srv.shutdown()

    log = err.decode("utf-8", "replace")
    checks = []
    checks.append(("bot reached ready state", "bot is @pydec_test_bot" in log))
    checks.append(("two documents sent", len(sent["docs"]) == 2))
    checks.append(("no-layer case answered in text", any("ما فيه ولا طبقة" in t for t in sent["texts"])))

    for d in sent["docs"]:
        checks.append(("document decodes to source",
                       d["bytes"] == SRC.encode() and d["filename"].endswith(".py")))
        checks.append(("caption names the layer", "b64 + zlib" in d["caption"] and "طبقة" in d["caption"]))

    bad = [c for c, ok in checks if not ok]
    for name, ok in checks:
        print("%s  %s" % ("PASS" if ok else "FAIL", name))
    print("\ncaptions: %s" % [d["caption"].replace("\n", " | ") for d in sent["docs"]])
    print("texts   : %s" % [t.replace("\n", " | ")[:80] for t in sent["texts"]])
    if bad:
        print("\nbot stderr:\n%s" % log[-2000:])
    return 0 if not bad and ok else 1


if __name__ == "__main__":
    sys.exit(main())
