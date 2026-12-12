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
        # Walking the bytecode catches structurally broken objects. A code object
        # from another Python version either raises here or misparses into
        # standalone CACHE entries / unknown opcodes, so this also tells 3.11,
        # 3.12 and 3.14 apart.
        for ins in dis.get_instructions(co):
            if ins.opname == "CACHE" or ins.opname.startswith("<"):
                return False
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

# bumped whenever the layer list changes; the bot prints it in diagnostics so a
# stale copy on a device is obvious at a glance
CORE_VERSION = "2.4-b32"

# every layer kind this engine can peel (base32 variants included)
LAYER_KINDS = ("b64", "b64-rev", "b32", "b32-rev", "zlib", "bz2", "lzma",
               "marshal", "pickle")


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


def _blob_like(b):
    """Does this constant look like an encoded payload?"""
    s = re.sub(rb"\s+", b"", b)
    if len(s) < 40:
        return False
    if re.fullmatch(rb"[A-Z2-7=]+", s):
        return True
    return bool(re.fullmatch(rb"[A-Za-z0-9+/=_-]+", s))


def _code_blob(co, min_len=200):
    """Pull a nested payload out of a code object's constants.

    PyObfuscate chains layers: the marshalled code object is itself a loader
    (`exec((_)(b'...'))`) whose bytes constant holds the next payload. Reading
    that constant statically keeps peeling without ever executing anything.
    """
    best = None
    stack = [co]
    while stack:
        c = stack.pop()
        for k in getattr(c, "co_consts", ()) or ():
            if isinstance(k, CODE_TYPE):
                stack.append(k)
            elif isinstance(k, (bytes, bytearray)):
                b = bytes(k)
                if len(b) >= min_len and _blob_like(b) and (best is None or len(b) > len(best)):
                    best = b
            elif isinstance(k, str):
                b = k.encode("utf-8", "ignore")
                if len(b) >= min_len and _blob_like(b) and (best is None or len(b) > len(best)):
                    best = b
    return best


def _b32(data):
    """base32 decode that tolerates missing padding and lowercase."""
    if isinstance(data, str):
        data = data.encode("ascii", "ignore")
    s = re.sub(rb"\s+", b"", data)
    if not s:
        raise ValueError("empty base32")
    pad = (-len(s)) % 8
    return base64.b32decode(s + b"=" * pad, casefold=True)


# PyObfuscate (htr-tech) style loader:
#   _ = lambda __ : __import__('marshal').loads(__import__('zlib').decompress(
#       __import__('base64').b32decode(__[::-1]))); exec((_)(b'...'))
_PYOBF = re.compile(rb"b32decode|lambda\s+__", re.I)


def detect_template(text):
    """Name the obfuscator template when the source matches a known one."""
    if isinstance(text, str):
        text = text.encode("utf-8", "ignore")
    if _PYOBF.search(text or b"") and b"exec" in (text or b""):
        return "PyObfuscate"
    return None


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
            ("b32-rev + zlib + marshal",
             lambda b=blob: marshal.loads(_bounded_decompress("zlib", _b32(b[::-1]), limit))),
            ("b32 + zlib + marshal",
             lambda b=blob: marshal.loads(_bounded_decompress("zlib", _b32(b), limit))),
            ("b32-rev + zlib", lambda b=blob: _bounded_decompress("zlib", _b32(b[::-1]), limit)),
            ("b32 + zlib", lambda b=blob: _bounded_decompress("zlib", _b32(b), limit)),
            ("b32-rev + marshal", lambda b=blob: marshal.loads(_b32(b[::-1]))),
            ("b32 + marshal", lambda b=blob: marshal.loads(_b32(b))),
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
        ("b32-rev + zlib + marshal",
         lambda: marshal.loads(_bounded_decompress("zlib", _b32(raw[::-1]), limit))),
        ("b32 + zlib + marshal",
         lambda: marshal.loads(_bounded_decompress("zlib", _b32(raw), limit))),
        ("b32-rev + zlib", lambda: _bounded_decompress("zlib", _b32(raw[::-1]), limit)),
        ("b32 + zlib", lambda: _bounded_decompress("zlib", _b32(raw), limit)),
        ("b32-rev + marshal", lambda: marshal.loads(_b32(raw[::-1]))),
        ("b32 + marshal", lambda: marshal.loads(_b32(raw))),
        ("b32", lambda: _b32(raw)),
        ("b32 + bz2", lambda: _bounded_decompress("bz2", _b32(raw), limit)),
        ("b32 + lzma", lambda: _bounded_decompress("lzma", _b32(raw), limit)),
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
    def __init__(self, layers, output, kind, reason, readable=True, template=None):
        self.layers = layers          # list of method labels, outermost first
        self.output = output          # str
        self.kind = kind              # "source" | "disassembly" | "repr"
        self.reason = reason          # why the loop stopped
        self.readable = readable      # False when the last layer is binary junk
        self.template = template      # known obfuscator template, when recognised

    @property
    def layer_count(self):
        return len(self.layers)

    def summary(self):
        return " -> ".join(self.layers)


def _control_ratio(text):
    if not text:
        return 1.0
    bad = sum(1 for ch in text if not (ch.isprintable() or ch in "\n\r\t"))
    return bad / len(text)


def _binary_note(raw):
    """Final layer is binary, not text: report it instead of pretending."""
    head = raw[:64]
    hexs = " ".join("%02x" % b for b in head)
    return ("# PY-DEC: the last layer is binary, not text.\n"
            "# This is what a marshal blob from a different Python version looks like.\n"
            "# size: %d bytes\n"
            "# first %d bytes (hex):\n%s\n" % (len(raw), len(head), hexs))


def _final_text(final, layers):
    if isinstance(final, CODE_TYPE):
        buf = io.StringIO()
        dis.dis(final, file=buf)
        head = ("# PY-DEC: disassembly of a marshal-loaded code object\n"
                "# layers: %s\n" % (" -> ".join(layers) if layers else "(none)"))

        # string constants are usually where the readable part lives
        seen, consts = set(), []
        stack = [final]
        while stack and len(consts) < 400:
            co = stack.pop()
            for c in getattr(co, "co_consts", ()):
                if isinstance(c, CODE_TYPE):
                    stack.append(c)
                elif isinstance(c, (str, bytes)) and len(c) > 2:
                    t = c.decode("utf-8", "replace") if isinstance(c, bytes) else c
                    if t not in seen:
                        seen.add(t)
                        consts.append(t)
        if consts:
            head += "\n# ---- string constants (%d) ----\n" % len(consts)
            head += "\n".join("# " + c.replace("\n", "\\n")[:200] for c in consts)
            head += "\n\n# ---- bytecode ----\n"

        return head + buf.getvalue(), "disassembly"

    if isinstance(final, (bytes, bytearray)):
        raw = bytes(final)
        try:
            txt = raw.decode("utf-8")
        except Exception:
            return _binary_note(raw), "binary"
        # a marshal blob of another CPython version decodes as latin-1 "text"
        # that is mostly control characters; that is not source, say so
        if _control_ratio(txt) > 0.05:
            return _binary_note(raw), "binary"
        return txt, "source"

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
    seen_code = set()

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
            sig = (len(current.co_code), hash(current.co_code))
            if sig in seen_code:
                reason = "code object repeated"
                break
            seen_code.add(sig)
            inner = _code_blob(current)
            if inner is not None:
                # only follow it when it really peels into another layer, so a
                # stray long string can never replace the real result
                try:
                    probe = decode_layer(inner, limit)
                except DecodeTooLarge:
                    raise
                except Exception:
                    probe = None
                if probe is not None:
                    reason = "nested loader"
                    current = inner
                    continue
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

    template = detect_template(_as_text(data)[1])

    if not layers:
        return Result([], "", "source", "no layers", False, template)

    text, kind = _final_text(current, layers)
    return Result(layers, text, kind, reason, _is_readable(text, kind), template)
