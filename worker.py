#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PY-DEC worker.

Runs *one* decode job under one specific CPython interpreter and prints the
result as JSON. The bot never decodes in its own process: it spawns this file
with the interpreter that matches the payload, so a crash, a segfault from
marshal, or a memory bomb only kills the worker.

stdin  : one JSON object
         {"data": "<base64>", "max_layers": 200, "max_output": 4194304,
          "strip": 0, "cpu_seconds": 15, "mem_bytes": 1073741824}
stdout : one JSON object
         {"ok": true, "layers": [...], "kind": "source", "reason": "...",
          "output": "<base64>", "size": 1234, "python": "3.12.16"}
         {"ok": false, "error": "..."}
"""

import base64
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _limits(cpu_seconds, mem_bytes):
    """Apply rlimits. Anything the platform refuses is skipped, never fatal.

    On Android/Termux RLIMIT_AS in particular can make CPython fail to start at
    all (bionic maps a lot of address space), so 0 means "no address-space cap".
    """
    try:
        import resource
    except Exception:
        return
    def _set(which, value):
        try:
            resource.setrlimit(which, (value, value))
        except Exception:
            pass
    _set(resource.RLIMIT_CPU, int(cpu_seconds))
    if int(mem_bytes) > 0:
        _set(resource.RLIMIT_AS, int(mem_bytes))
    _set(resource.RLIMIT_FSIZE, 8 * 1024 * 1024)
    _set(resource.RLIMIT_CORE, 0)
    _set(resource.RLIMIT_NPROC, 64)


def main():
    job = json.loads(sys.stdin.read() or "{}")
    _limits(job.get("cpu_seconds", 15), job.get("mem_bytes", 1024 ** 3))

    # import after limits so a big module import is already capped
    import pydec_core

    data = base64.b64decode(job.get("data") or "")
    strip = int(job.get("strip") or 0)
    if strip:
        data = data[strip:]

    try:
        res = pydec_core.decode_chain(
            data,
            max_layers=int(job.get("max_layers") or pydec_core.DEFAULT_MAX_LAYERS),
            limit=int(job.get("max_output") or pydec_core.DEFAULT_MAX_OUTPUT),
        )
    except pydec_core.DecodeTooLarge as e:
        print(json.dumps({"ok": False, "error": "too_large", "detail": str(e)}))
        return 0
    except MemoryError:
        print(json.dumps({"ok": False, "error": "memory"}))
        return 0

    out = res.output.encode("utf-8", "replace")
    print(json.dumps({
        "ok": True,
        "layers": res.layers,
        "kind": res.kind,
        "readable": res.readable,
        "template": res.template,
        "reason": res.reason,
        "size": len(out),
        "output": base64.b64encode(out).decode("ascii"),
        "python": "%d.%d.%d" % sys.version_info[:3],
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
