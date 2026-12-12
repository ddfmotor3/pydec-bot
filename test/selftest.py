#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Engine + interpreter test for the PY-DEC bot.

Run with the *bot's* interpreter (3.12 here); the test itself spawns whichever
interpreters are registered, so marshal samples are produced and decoded by the
same version.

    python3.12 test/selftest.py
"""

import base64
import os
import pickle
import subprocess
import sys
import tempfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import bot  # noqa: E402

SRC = (
    "print('hello from pydec test')\n"
    "for i in range(3):\n"
    "    print(i * 7)\n"
)

GEN_MARSHAL = r"""
import base64, marshal, sys, zlib
src = open(sys.argv[1], 'rb').read()
code = compile(src, 'sample.py', 'exec')
open(sys.argv[2], 'wb').write(base64.b64encode(zlib.compress(marshal.dumps(code))))
"""

GEN_B32 = r"""
import base64, marshal, sys, zlib
src = open(sys.argv[1], 'rb').read()
code = compile(src, 'sample.py', 'exec')
raw = marshal.dumps(code)
open(sys.argv[2], 'wb').write(base64.b32encode(zlib.compress(raw))[::-1])
"""

GEN_PYC = r"""
import py_compile, sys
py_compile.compile(sys.argv[1], cfile=sys.argv[2], doraise=True)
"""

results = []


def check(name, ok, detail=""):
    results.append(ok)
    print("%s  %-42s %s" % ("PASS" if ok else "FAIL", name, detail))


def evil_pickle():
    """pickle that would run `touch <marker>` if it were ever executed."""
    return (
        b"cos\nsystem\n(S'touch " + MARKER.encode() + b"'\ntR."
    )


MARKER = "/tmp/pydec_selftest_pwned"


def main():
    bot.INTERPS = bot.discover_interpreters()
    bot.PRIMARY = next((i for i in bot.INTERPS if i.short == bot.DEFAULT_PY), None) or bot.INTERPS[0]
    print("interpreters: %s" % ", ".join("%s (%s)" % (i.short, i.path) for i in bot.INTERPS))
    print("primary     : %s\n" % bot.PRIMARY.short)

    tmp = tempfile.mkdtemp(prefix="pydec-test-")
    srcfile = os.path.join(tmp, "sample.py")
    with open(srcfile, "w") as f:
        f.write(SRC)

    # ---- 1. base64 + zlib ---------------------------------------------------
    data = base64.b64encode(zlib.compress(SRC.encode()))
    res, interp = bot.decode_bytes(data)
    check("b64 + zlib", bool(res) and res["layers"] == ["b64 + zlib"]
          and base64.b64decode(res["output"]).decode() == SRC,
          str(res and res["layers"]))

    # ---- 2. reversed base64 + zlib -----------------------------------------
    data = base64.b64encode(zlib.compress(SRC.encode()))[::-1]
    res, interp = bot.decode_bytes(data)
    check("b64-rev + zlib", bool(res) and res["layers"] == ["b64-rev + zlib"]
          and base64.b64decode(res["output"]).decode() == SRC,
          str(res and res["layers"]))

    # ---- 3. per-version marshal (the reason for the interpreter registry) ---
    for it in bot.INTERPS:
        out = os.path.join(tmp, "marshal_%s.b64" % it.short)
        p = subprocess.run([it.path, "-c", GEN_MARSHAL, srcfile, out],
                           capture_output=True)
        if p.returncode != 0:
            check("marshal %s: generate" % it.short, False, p.stderr.decode()[-200:])
            continue
        blob = open(out, "rb").read()
        res, used = bot.decode_bytes(blob)
        text = base64.b64decode(res["output"]).decode("utf-8", "replace") if res and res.get("ok") else ""
        check("b64+zlib+marshal (%s)" % it.short,
              bool(res) and res["kind"] == "disassembly" and "pydec test" in text
              and used is not None and used.short == it.short,
              "decoded by %s, %d layers" % (used.short if used else "?", len(res["layers"]) if res else 0))

        # ---- 4. .pyc magic detection -> same interpreter -------------------
        pyc = os.path.join(tmp, "sample_%s.pyc" % it.short)
        p = subprocess.run([it.path, "-c", GEN_PYC, srcfile, pyc], capture_output=True)
        if p.returncode != 0:
            check("pyc %s: generate" % it.short, False, p.stderr.decode()[-200:])
            continue
        raw = open(pyc, "rb").read()
        res, used = bot.decode_bytes(raw)
        text = base64.b64decode(res["output"]).decode("utf-8", "replace") if res and res.get("ok") else ""
        check("pyc magic -> %s" % it.short,
              bool(res) and res["kind"] == "disassembly" and "pydec test" in text
              and used is not None and used.short == it.short,
              "magic %s" % raw[:4].hex())

    # ---- 5. pickle layer decodes safely ------------------------------------
    data = base64.b64encode(pickle.dumps(SRC, protocol=2))
    res, interp = bot.decode_bytes(data)
    check("b64 + pickle (safe)", bool(res) and res["layers"] == ["b64 + pickle"]
          and base64.b64decode(res["output"]).decode() == SRC,
          str(res and res["layers"]))

    # ---- 6. hostile pickle must not execute --------------------------------
    if os.path.exists(MARKER):
        os.unlink(MARKER)
    data = base64.b64encode(evil_pickle())
    res, interp = bot.decode_bytes(data)
    check("hostile pickle blocked", res is None and not os.path.exists(MARKER),
          "no layers, marker %s" % ("ABSENT" if not os.path.exists(MARKER) else "CREATED!"))

    # ---- 7. compression bomb is refused ------------------------------------
    bomb = base64.b64encode(zlib.compress(b"\0" * (64 * 1024 * 1024)))
    res, interp = bot.decode_bytes(bomb)
    check("zlib bomb refused", bool(res) and res.get("error") == "too_large",
          "input %d bytes -> %s" % (len(bomb), res and res.get("error")))

    # ---- 8. plain source: no layers, told honestly -------------------------
    res, interp = bot.decode_bytes(SRC.encode())
    check("plain source -> no layers", res is None)

    # ---- 9. junk does not crash the bot ------------------------------------
    # deterministic junk: os.urandom occasionally peels a bogus layer, which made
    # this check flaky
    junk = bytes(range(256)) * 16
    res, interp = bot.decode_bytes(junk)
    check("random bytes -> no layers", res is None, str(res and res.get("layers")))

    # ---- 10. a foreign marshal blob must never come back as "source" -------
    # 3.12 cannot load a 3.11 marshal blob, but the blob itself decodes as
    # latin-1 text; that used to be reported as readable source (mafla case)
    py311 = next((i for i in bot.INTERPS if i.short == "3.11"), None)
    if py311:
        import pydec_core
        b32file = os.path.join(tmp, "m311_b32.txt")
        p = subprocess.run([py311.path, "-c", GEN_B32, srcfile, b32file],
                           capture_output=True)
        if p.returncode != 0:
            check("b32(3.11) generate", False, p.stderr.decode()[-200:])
        else:
            r = pydec_core.decode_chain(open(b32file, "rb").read())
            check("foreign marshal blob -> binary, not source",
                  r.kind == "binary" and not r.readable
                  and r.layers == ["b32-rev + zlib"],
                  "%s / readable=%s / %s" % (r.kind, r.readable, r.layers))

    ok = all(results)
    print("\n%d/%d checks passed" % (sum(1 for r in results if r), len(results)))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
