from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

REDACTED = "[REDACTED]"

SECRET_WORDS: tuple[str, ...] = (
    "password", "passwd", "pass",
    "secret", "api_key", "apikey", "api-key",
    "token", "auth_token", "access_token",
    "private_key", "private-key",
    "connection_string", "dsn", "database_url",
    "aws_secret", "aws_access",
)

# A quoted value on one line; the closing quote may be missing.
_QUOTED = r'"[^"\\\n]*(?:\\.[^"\\\n]*)*"?|' r"'[^'\\\n]*(?:\\.[^'\\\n]*)*'?"


@lru_cache(maxsize=256)
def _patterns(words: tuple[str, ...]) -> tuple[re.Pattern[str], re.Pattern[str]]:
    keys = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return (
        # password=x, password: "x y"
        re.compile(rf"(?i)({keys})\s*[:=]\s*(?:(?:{_QUOTED})\S*|\S+)"),
        # "password": "x", 'password' => 'x'
        re.compile(
            rf"(?i)({keys})([\"'])(\s*(?:=>|[:=])\s*)(?:{_QUOTED}|[\[{{].*|[^\s,}}\]]+)"
        ),
    )


def _hide(words: tuple[str, ...], content: str, name: str | None = None) -> str:
    plain, quoted = _patterns(words)
    content = quoted.sub(lambda m: f"{m[1]}{m[2]}{m[3]}{m[2]}{REDACTED}{m[2]}", content)
    return plain.sub(lambda m: f"{name or m[1]}: {REDACTED}", content)


class Redactor:
    def redact(self, content: str, source_redact: list[Any] | None = None) -> str:
        lowered = content.lower()
        if any(word in lowered for word in SECRET_WORDS):
            content = _hide(SECRET_WORDS, content)

        for rule in source_redact or []:
            if isinstance(rule, str):
                content = _hide((rule,), content, rule)
            elif isinstance(rule, dict) and "pattern" in rule and "replacement" in rule:
                content = re.sub(rule["pattern"], rule["replacement"], content)

        return content
