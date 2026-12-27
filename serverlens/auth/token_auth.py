from __future__ import annotations

import hashlib
import secrets
import time
from datetime import datetime
from typing import TYPE_CHECKING

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

if TYPE_CHECKING:
    from serverlens.config import Config

_ph = PasswordHasher(time_cost=4, memory_cost=65536, parallelism=1)


class TokenAuth:
    def __init__(self, config: Config) -> None:
        self._tokens = config.get_tokens()
        self._max_failed = config.get_max_failed_attempts()
        self._lockout_minutes = config.get_lockout_minutes()
        self._failed: dict[str, dict] = {}
        # SHA-256 of tokens that already passed argon2 → their config entry.
        self._verified: dict[bytes, dict] = {}

    def is_verified(self, auth_header: str, client_ip: str = "127.0.0.1") -> bool:
        """Cheap check for a token that verify() has accepted before."""
        entry = self._verified.get(_digest(auth_header[7:]))
        if (
            entry is None or not auth_header.startswith("Bearer ")
            or _is_expired(entry) or self._is_locked_out(client_ip)
        ):
            return False
        self._clear_failures(client_ip)
        return True

    def verify(self, auth_header: str, client_ip: str = "127.0.0.1") -> bool:
        if self._is_locked_out(client_ip):
            return False

        if self.is_verified(auth_header, client_ip):
            return True

        if not auth_header.startswith("Bearer "):
            self._record_failure(client_ip)
            return False

        token = auth_header[7:]
        if not token:
            self._record_failure(client_ip)
            return False

        for entry in self._tokens:
            token_hash = entry.get("hash", "")
            if _is_expired(entry):
                continue

            try:
                _ph.verify(token_hash, token)
                self._verified[_digest(token)] = entry
                self._clear_failures(client_ip)
                return True
            except VerifyMismatchError:
                continue
            except Exception:
                continue

        self._record_failure(client_ip)
        return False

    @staticmethod
    def generate_token() -> str:
        return "sl_" + secrets.token_hex(32)

    @staticmethod
    def hash_token(token: str) -> str:
        return _ph.hash(token)

    def _is_locked_out(self, client_ip: str) -> bool:
        entry = self._failed.get(client_ip)
        if not entry:
            return False

        locked_until = entry.get("locked_until", 0)
        if locked_until > 0:
            if locked_until > time.time():
                return True
            self._failed.pop(client_ip, None)

        return False

    def _record_failure(self, client_ip: str) -> None:
        # 0 = no lockout. Behind shared egress IPs (e.g. a cloud MCP client) one
        # stranger with a wrong token would otherwise lock everybody out.
        if self._max_failed == 0:
            return

        entry = self._failed.setdefault(client_ip, {"count": 0, "locked_until": 0})
        entry["count"] += 1
        if entry["count"] >= self._max_failed:
            entry["locked_until"] = time.time() + self._lockout_minutes * 60

    def _clear_failures(self, client_ip: str) -> None:
        self._failed.pop(client_ip, None)


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8", "surrogateescape")).digest()


def _is_expired(entry: dict) -> bool:
    expires = entry.get("expires", "")
    if not expires:
        return False
    try:
        return datetime.fromisoformat(expires).timestamp() < time.time()
    except ValueError:
        return True
