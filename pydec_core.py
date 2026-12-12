#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PY-DEC core engine (headless).

Adapted from PY-DEC by BIZ FACTORY (MIT, https://github.com/mkhossainx/PY-DEC).
Same layer-detection order and heuristics as the original CLI, with three changes
that matter for running it as a public bot:

  1. pickle is decoded with a *restricted* unpickler: any attempt to look up a
     global (the opcode that lets a pickle import a module or call a function)
     is refused, so unpickling can never execute code. Strings/bytes/dicts of
     primitives still decode normally.
  2. every decompression is bounded (max_output_bytes), so a compression bomb
     raises instead of eating the machine's RAM.
  3. a layer that returns byte-identical output stops the loop (no no-progress
     spin), and the chain of applied methods is reported back.

Runs unchanged on CPython 3.12 and 3.14.
"""

import base64
import bz2
import dis
import io
import lzma
import marshal
import pickle
import re
import types
import zlib

CODE_TYPE = types.CodeType

# First opcode of any code object compiled by this interpreter (RESUME on 3.11+).
# Used to tell a real marshal load from a cross-version parse that "succeeds"
# but yields garbage bytecode.
try:
    _RESUME = compile("pass", "<pydec>", "exec").co_code[0]
    _HAS_RESUME = "RESUME" in dis.opmap
except Exception:  # pragma: no cover
    _RESUME = None
    _HAS_RESUME = False


def _code_object_sane(co):
    """True only for a code object that this interpreter really produced."""
    if not isinstance(co, CODE_TYPE):
        return False
    try:
        code = bytes(co.co_code)
        if len(code) < 2:
            return False
        if _HAS_RESUME and code[0] != _RESUME:
            return False
        if not isinstance(co.co_names, tuple) or not all(isinstance(n, str) for n in co.co_names):
            return False
        if not isinstance(co.co_consts, tuple):
            return False
        # walking the bytecode catches structurally broken objects
        for _ in dis.get_instructions(co):
            pass
        return True
    except Exception:
        return False


def _plausible_payload(obj):
    """Reject the junk that marshal/pickle happily return for foreign bytes."""
    if isinstance(obj, CODE_TYPE):
        return _code_object_sane(obj)
    if isinstance(obj, (bytes, bytearray)):
        return len(obj) > 0
    if isinstance(obj, str):
        return len(obj) > 0
    if isinstance(obj, (tuple, list)):
        return len(obj) > 0 and all(isinstance(x, (str, bytes, CODE_TYPE)) for x in obj)
    if isinstance(obj, dict):
        return bool(obj) and all(isinstance(k, str) for k in obj)
    return False

DEFAULT_MAX_LAYERS = 200
DEFAULT_MAX_OUTPUT = 4 * 1024 * 1024  # 4 MiB per layer


class DecodeTooLarge(Exception):
    """Raised when a layer would expand past max_output_bytes."""


# ---------------------------------------------------------------- pickle safety

class _RestrictedUnpickler(pickle.Unpickler):
    """Unpickler that can never import or call anything.

    pickle's GLOBAL / STACK_GLOBAL opcodes call find_class(); refusing every
    lookup there removes the whole remote-code-execution surface while leaving
    the primitive opcodes (strings, bytes, ints, lists, dicts, tuples) working.
    """

    def find_class(self, module, name):
        raise pickle.UnpicklingError(
            "pickle global lookup blocked: %s.%s" % (module, name)
        )

    def persistent_load(self, pid):
        raise pickle.UnpicklingError("pickle persistent_load blocked")


def safe_pickle_loads(data):
    return _RestrictedUnpickler(io.BytesIO(data)).load()


# ---------------------------------------------------------------- helpers

def _as_text(data):
    """Return (raw_bytes, text_or_empty)."""
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
        try:
            return raw, raw.decode("utf-8", "ignore")
        except Exception:
            return raw, ""
    if isinstance(data, str):
        return data.encode("utf-8", "ignore"), data
    raw = bytes(data)
    return raw, ""


def _extract_blob(text):
    """Pull the payload out of a b'...' / b"..." literal (longest wins)."""
    candidates = []
    for q in ("'", '"'):
        for m in re.finditer(r'b' + re.escape(q) + r'([^' + re.escape(q) + r']+)' + re.escape(q), text):
            candidates.append(m.group(1))
    if not candidates:
        stripped = text.strip()
        if stripped and len(stripped) > 20:
            return stripped
        return None
    return max(candidates, key=len)


def _looks_encoded(text):
    """Heuristic: does this still look like an encoded blob?"""
    if not text:
        return False
    stripped = text.strip()
    if not stripped:
        return False
    if len(stripped) > 80:
        non_b64 = re.sub(r'[A-Za-z0-9+/=\s]', '', stripped)
        if len(non_b64) / len(stripped) < 0.05:
            return True
    return False


def _bounded_decompress(kind, data, limit):
    """Decompress with a hard cap on the output size."""
    if kind == "zlib":
        d = zlib.decompressobj()
        out = d.decompress(data, limit + 1)
    elif kind == "bz2":
        d = bz2.BZ2Decompressor()
        out = d.decompress(data, limit + 1)
    elif kind == "lzma":
        d = lzma.LZMADecompressor()
        out = d.decompress(data, limit + 1)
    else:  # pragma: no cover - programming error
        raise ValueError("unknown codec %r" % (kind,))
    if len(out) > limit:
        raise DecodeTooLarge("%s output over %d bytes" % (kind, limit))
    return out


# ---------------------------------------------------------------- one layer

def decode_layer(data, limit=DEFAULT_MAX_OUTPUT):
    """Try every known combination on one layer.

    Returns (decoded, label) or None.
    """
    raw, text = _as_text(data)
    candidates = []

    blob = _extract_blob(text)
    if blob:
        candidates += [
            ("b64-rev + zlib", lambda b=blob: _bounded_decompress("zlib", base64.b64decode(b[::-1]), limit)),
            ("b64 + zlib", lambda b=blob: _bounded_decompress("zlib", base64.b64decode(b), limit)),
            ("b64 + marshal", lambda b=blob: marshal.loads(base64.b64decode(b))),
            ("b64-rev + zlib + marshal",
             lambda b=blob: marshal.loads(_bounded_decompress("zlib", base64.b64decode(b[::-1]), limit))),
        ]

    candidates += [
        ("b64 + zlib", lambda: _bounded_decompress("zlib", base64.b64decode(raw), limit)),
        ("b64-rev + zlib", lambda: _bounded_decompress("zlib", base64.b64decode(raw[::-1]), limit)),
        ("b64 + marshal", lambda: marshal.loads(base64.b64decode(raw))),
        ("b64-rev + marshal", lambda: marshal.loads(base64.b64decode(raw[::-1]))),
        ("b64 + zlib + marshal",
         lambda: marshal.loads(_bounded_decompress("zlib", base64.b64decode(raw), limit))),
        ("b64-rev + zlib + marshal",
         lambda: marshal.loads(_bounded_decompress("zlib", base64.b64decode(raw[::-1]), limit))),
        ("zlib + marshal", lambda: marshal.loads(_bounded_decompress("zlib", raw, limit))),
        ("zlib", lambda: _bounded_decompress("zlib", raw, limit)),
        ("marshal", lambda: marshal.loads(raw)),
        ("b64 + bz2", lambda: _bounded_decompress("bz2", base64.b64decode(raw), limit)),
        ("b64 + lzma", lambda: _bounded_decompress("lzma", base64.b64decode(raw), limit)),
        ("b64 + pickle", lambda: safe_pickle_loads(base64.b64decode(raw))),
        ("bz2", lambda: _bounded_decompress("bz2", raw, limit)),
        ("lzma", lambda: _bounded_decompress("lzma", raw, limit)),
    ]

    for label, fn in candidates:
        try:
            out = fn()
        except DecodeTooLarge:
            raise
        except Exception:
            continue
        if not _plausible_payload(out):
            continue          # marshal/pickle "loaded" something meaningless
        return out, label
    return None


# ---------------------------------------------------------------- whole chain

def _is_readable(text, kind):
    """Is the final layer something a human can actually read?"""
    if kind == "disassembly":
        return True
    if kind != "source":
        return False
    if not text or not text.strip():
        return False
    sample = text[:20000]
    good = sum(1 for ch in sample if ch.isprintable() or ch in "\n\r\t")
    return good / len(sample) >= 0.85


class Result(object):
    def __init__(self, layers, output, kind, reason, readable=True):
        self.layers = layers          # list of method labels, outermost first
        self.output = output          # str
        self.kind = kind              # "source" | "disassembly" | "repr"
        self.reason = reason          # why the loop stopped
        self.readable = readable      # False when the last layer is binary junk

    @property
    def layer_count(self):
        return len(self.layers)

    def summary(self):
        return " -> ".join(self.layers)


def _final_text(final, layers):
    if isinstance(final, CODE_TYPE):
        buf = io.StringIO()
        dis.dis(final, file=buf)
        head = ("# PY-DEC: disassembly of a marshal-loaded code object\n"
                "# layers: %s\n\n" % (" -> ".join(layers) if layers else "(none)"))
        return head + buf.getvalue(), "disassembly"

    if isinstance(final, (bytes, bytearray)):
        try:
            return bytes(final).decode("utf-8"), "source"
        except Exception:
            return bytes(final).decode("latin-1"), "source"

    if isinstance(final, str):
        return final, "source"

    # primitive object out of a pickle layer
    return repr(final), "repr"


def decode_chain(data, max_layers=DEFAULT_MAX_LAYERS, limit=DEFAULT_MAX_OUTPUT):
    """Peel layers until nothing decodes any more.

    Never executes the payload: pickle goes through the restricted unpickler and
    nothing is ever eval'd, imported or exec'd.
    """
    current = data
    layers = []
    reason = "no more layers"

    for _ in range(max_layers):
        found = decode_layer(current, limit)
        if found is None:
            break
        decoded, label = found

        # no-progress guard: identical bytes means we are done, not looping
        try:
            same = _as_text(decoded)[0] == _as_text(current)[0]
        except Exception:
            same = False
        if same:
            reason = "layer made no change"
            break

        layers.append(label)
        current = decoded

        if isinstance(current, CODE_TYPE):
            reason = "code object"
            break

        if isinstance(current, (bytes, bytearray)):
            try:
                txt = bytes(current).decode("utf-8")
            except Exception:
                continue
            if "b'" not in txt and 'b"' not in txt and not _looks_encoded(txt):
                reason = "plain source"
                break
        elif isinstance(current, str):
            if "b'" not in current and 'b"' not in current and not _looks_encoded(current):
                reason = "plain source"
                break
    else:
        reason = "hit max layers"

    if not layers:
        return Result([], "", "source", "no layers", False)

    text, kind = _final_text(current, layers)
    return Result(layers, text, kind, reason, _is_readable(text, kind))
