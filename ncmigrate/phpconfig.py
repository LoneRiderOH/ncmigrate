"""Minimal parser for Nextcloud's config/config.php.

Nextcloud's config.php is a PHP file that assigns a (possibly nested) array
literal to ``$CONFIG``.  We don't want to require a PHP interpreter on the
machine running the migration (the old server is offline), so this module
implements a small tokenizer/parser for the subset of PHP that appears in
config.php files: string/int/float/bool/null literals, ``array(...)`` and
``[...]`` with optional ``key =>`` pairs, comments, and trailing commas.
"""
from __future__ import annotations

import re
from typing import Any

_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
  | (?P<comment>//[^\n]*|\#[^\n]*|/\*.*?\*/)
  | (?P<sq>'(?:[^'\\]|\\.)*')
  | (?P<dq>"(?:[^"\\]|\\.)*")
  | (?P<num>-?(?:0x[0-9a-fA-F]+|\d+\.\d*(?:[eE][-+]?\d+)?|\d+(?:[eE][-+]?\d+)?))
  | (?P<arrow>=>)
  | (?P<word>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<var>\$[A-Za-z_][A-Za-z0-9_]*)
  | (?P<punct>[\[\](),;=])
    """,
    re.VERBOSE | re.DOTALL,
)

_DQ_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "v": "\v", "f": "\f",
               "\\": "\\", "$": "$", '"': '"', "0": "\0", "e": "\x1b"}


class PhpConfigError(ValueError):
    pass


def _tokenize(src: str):
    pos = 0
    # Strip opening tag(s)
    src = re.sub(r"^\s*<\?php", "", src, count=1)
    src = src.replace("?>", "")
    n = len(src)
    while pos < n:
        m = _TOKEN_RE.match(src, pos)
        if not m:
            raise PhpConfigError(f"Unexpected character at offset {pos}: {src[pos:pos+30]!r}")
        pos = m.end()
        kind = m.lastgroup
        if kind in ("ws", "comment"):
            continue
        yield kind, m.group(kind)


def _unquote_single(s: str) -> str:
    body = s[1:-1]
    return re.sub(r"\\([\\'])", r"\1", body)


def _unquote_double(s: str) -> str:
    body = s[1:-1]
    out = []
    i = 0
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in _DQ_ESCAPES:
                out.append(_DQ_ESCAPES[nxt])
                i += 2
                continue
            if nxt == "x" and re.match(r"[0-9a-fA-F]{1,2}", body[i + 2:i + 4]):
                hx = re.match(r"[0-9a-fA-F]{1,2}", body[i + 2:i + 4]).group(0)
                out.append(chr(int(hx, 16)))
                i += 2 + len(hx)
                continue
        out.append(c)
        i += 1
    return "".join(out)


class _Parser:
    def __init__(self, tokens):
        self.tokens = list(tokens)
        self.i = 0

    def peek(self, offset=0):
        j = self.i + offset
        return self.tokens[j] if j < len(self.tokens) else (None, None)

    def take(self, kind=None, value=None):
        tok = self.peek()
        if tok[0] is None:
            raise PhpConfigError("Unexpected end of input")
        if kind and tok[0] != kind:
            raise PhpConfigError(f"Expected {kind}, got {tok}")
        if value is not None and tok[1] != value:
            raise PhpConfigError(f"Expected {value!r}, got {tok}")
        self.i += 1
        return tok

    def parse_value(self) -> Any:
        kind, val = self.peek()
        if kind == "sq":
            self.i += 1
            return _unquote_single(val)
        if kind == "dq":
            self.i += 1
            return _unquote_double(val)
        if kind == "num":
            self.i += 1
            if val.lower().startswith(("0x", "-0x")):
                return int(val, 16)
            if any(ch in val for ch in ".eE"):
                return float(val)
            return int(val)
        if kind == "word":
            low = val.lower()
            if low == "true":
                self.i += 1
                return True
            if low == "false":
                self.i += 1
                return False
            if low == "null":
                self.i += 1
                return None
            if low == "array":
                self.i += 1
                self.take("punct", "(")
                return self.parse_array_body(")")
            # Constant such as PHP_INT_MAX or \OC\... - keep as string
            self.i += 1
            return val
        if kind == "punct" and val == "[":
            self.i += 1
            return self.parse_array_body("]")
        raise PhpConfigError(f"Unexpected token {kind} {val!r}")

    def parse_array_body(self, closer: str):
        items: list[tuple[Any, Any]] = []
        auto_idx = 0
        while True:
            kind, val = self.peek()
            if kind == "punct" and val == closer:
                self.i += 1
                break
            first = self.parse_value()
            if self.peek() == ("arrow", "=>"):
                self.i += 1
                value = self.parse_value()
                key = first
                if isinstance(key, int):
                    auto_idx = max(auto_idx, key + 1)
            else:
                key, value = auto_idx, first
                auto_idx += 1
            items.append((key, value))
            kind, val = self.peek()
            if kind == "punct" and val == ",":
                self.i += 1
        # Represent PHP lists as Python lists, maps as dicts
        if all(isinstance(k, int) for k, _ in items) and [k for k, _ in items] == list(range(len(items))):
            return [v for _, v in items]
        return {k: v for k, v in items}


def parse_config_php(source: str) -> dict:
    """Parse the text of a Nextcloud config.php and return the $CONFIG dict."""
    tokens = list(_tokenize(source))
    p = _Parser(tokens)
    # Find `$CONFIG = <value> ;`
    while p.i < len(p.tokens):
        kind, val = p.peek()
        if kind == "var" and val == "$CONFIG" and p.peek(1) == ("punct", "="):
            p.i += 2
            result = p.parse_value()
            if isinstance(result, list):
                result = {i: v for i, v in enumerate(result)}
            return result
        p.i += 1
    raise PhpConfigError("No `$CONFIG = ...;` assignment found")


def load_config_php(path: str) -> dict:
    with open(path, "r", encoding="utf-8-sig") as fh:
        return parse_config_php(fh.read())
