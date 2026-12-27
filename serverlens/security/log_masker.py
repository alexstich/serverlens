from __future__ import annotations

import json
import re
from typing import Any

from serverlens.security.redactor import REDACTED, SECRET_WORDS, Redactor

MASK = "[MASKED]"

# Key names are cut at 200 characters to keep the scan linear.
_KEY = re.compile(r'"((?:[^"\\]|\\u[0-9a-fA-F]{4}){1,200})"\s*:\s*')
# The same key inside JSON that is itself a string value: \"key\":
_ESCAPED_KEY = re.compile(
    r'(?<!\\)\\+"((?:[^"\\]|\\+u[0-9a-fA-F]{4}){1,200})\\+"\s*:(?!\s*\\*"\[MASKED\])'
)
_STRING = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"', re.DOTALL)
_SCALAR = re.compile(r"[^,}\]]*")
_SURROGATE = re.compile("[\ud800-\udfff]")
_DECODER = json.JSONDecoder(strict=False)


class LogMasker:
    """Hides values in log lines before they leave the server.

    ``mask_fields`` hides whole fields of JSON logs by key, at any depth, also in
    JSON that has a prefix, is cut off, or sits inside a string value.
    ``redact`` takes the same rules as config sources and works on any text;
    the built-in secret patterns are applied along with it.

    Only the hidden values are replaced: the rest of the line stays as written, so
    a search finds it in its original form. When the end of a value cannot be
    determined, the rest of the line is hidden.
    """

    def __init__(self, fields: list[str], redact: list[Any]) -> None:
        self._fields = {f.lower() for f in fields}
        self._redact = redact
        self._redactor = Redactor()
        words = [r for r in redact if isinstance(r, str)]
        # Same as in Redactor: the word may be the end of a longer key (db_password).
        self._secret_keys = tuple(w.lower() for w in (*SECRET_WORDS, *words))
        self._replacements = [
            MASK,
            *(f"{w}: {REDACTED}" for w in (*SECRET_WORDS, *words)),
            *(r["replacement"] for r in redact if isinstance(r, dict)),
        ]

    @classmethod
    def from_source(cls, source: dict[str, Any]) -> LogMasker | None:
        """Raises ValueError for malformed rules: a typo must not turn masking off."""
        fields = source.get("mask_fields") or []
        redact = source.get("redact") or []
        fields = [fields] if isinstance(fields, str) else fields
        redact = [redact] if isinstance(redact, (str, dict)) else redact

        if not isinstance(fields, list) or not all(isinstance(f, str) and f for f in fields):
            raise ValueError("mask_fields must be a list of field names")
        if not isinstance(redact, list) or not all(_is_redact_rule(r) for r in redact):
            raise ValueError("redact must be a list of words or {pattern, replacement} rules")
        return cls(fields, redact) if fields or redact else None

    def mask(self, line: str) -> str:
        return self._redactor.redact(self._mask_json(line), self._redact)

    def may_produce(self, query: str) -> bool:
        """Whether masking could put ``query`` into a line that did not contain it."""
        return any(r and (r in query or query in r) for r in (*self._replacements, REDACTED))

    def _mask_json(self, line: str) -> str:
        parts: list[str] = []
        done = pos = 0
        while (m := _KEY.search(line, pos)) is not None:
            pos = m.end()
            if self._is_hidden(m[1]):
                parts += [line[done:pos], f'"{MASK}"']
                done = pos = _value_end(line, pos)
        line = "".join(parts) + line[done:]

        if self._find_escaped(line) is not None:
            line = _STRING.sub(self._mask_string, line)
            # Still there: the string is cut off or malformed.
            m = self._find_escaped(line)
            if m is not None:
                line = line[:m.end()] + MASK
        return line

    def _mask_string(self, m: re.Match[str]) -> str:
        literal = m[0]
        if self._find_escaped(literal) is None:
            return literal
        try:
            text = _DECODER.decode(literal)
        except ValueError:
            return literal
        text = self._mask_json(text)
        # A lone surrogate (half of a cut emoji) cannot be sent as UTF-8: keep it escaped.
        ascii_only = literal.isascii() or _SURROGATE.search(text) is not None
        return json.dumps(text, ensure_ascii=ascii_only)

    def _find_escaped(self, line: str) -> re.Match[str] | None:
        if '\\"' not in line:
            return None
        return next((m for m in _ESCAPED_KEY.finditer(line) if self._is_hidden(m[1])), None)

    def _is_hidden(self, key: str) -> bool:
        if "\\" in key:
            key = _DECODER.decode('"' + re.sub(r"\\+", r"\\", key) + '"')
        key = key.lower()
        return key in self._fields or key.endswith(self._secret_keys)


def _is_redact_rule(rule: Any) -> bool:
    if isinstance(rule, str):
        return bool(rule)
    if not isinstance(rule, dict):
        return False
    pattern, replacement = rule.get("pattern"), rule.get("replacement")
    if not isinstance(pattern, str) or not isinstance(replacement, str):
        return False
    try:
        re.compile(pattern)
    except re.error:
        return False
    return True


def _value_end(line: str, start: int) -> int:
    """End of the JSON value at ``start``; end of the line if it is cut off or malformed."""
    first = line[start:start + 1]
    if first == '"':
        m = _STRING.match(line, start)
        return m.end() if m is not None else len(line)
    if first in ("[", "{"):
        try:
            return _DECODER.raw_decode(line, start)[1]
        except (ValueError, RecursionError):
            return len(line)
    m = _SCALAR.match(line, start)
    return m.end() if m is not None else len(line)
