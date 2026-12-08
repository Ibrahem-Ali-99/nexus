"""Client API keys (AC-1, SECURITY §4).

Format ``nx-<env>-<prefix>-<secret>``: ``prefix`` is a public lookup handle, ``secret`` 256 bits
from the OS CSPRNG. Storage holds only ``HMAC-SHA-256(pepper[pepper_id], secret)`` and the
pepper id, so peppers rotate without invalidating existing keys. A slow KDF is unnecessary for
256-bit random secrets. Comparison is constant-time.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass

KEY_PATTERN = re.compile(r"^nx-([a-z]{2,12})-([0-9a-f]{16})-([A-Za-z0-9_-]{43})$")
# Admin credentials (ADR-023): the same scheme under a distinct tag, so a client key can never
# be presented as an admin credential or the reverse.
ADMIN_PATTERN = re.compile(r"^nxa-([a-z]{2,12})-([0-9a-f]{16})-([A-Za-z0-9_-]{43})$")
SECRET_BYTES = 32
MIN_PEPPER_BYTES = 32


class InvalidKeyFormatError(ValueError):
    """The presented string is not a NEXUS key."""


@dataclass(frozen=True)
class ParsedKey:
    env: str
    prefix: str
    secret: str


@dataclass(frozen=True)
class IssuedKey:
    plaintext: str  # shown to the caller exactly once, never stored or logged
    prefix: str
    hash: bytes
    pepper_id: int


class Peppers:
    """Versioned server-side HMAC keys, parsed from ``NEXUS_KEY_PEPPERS``."""

    def __init__(self, peppers: dict[int, bytes], current: int) -> None:
        if current not in peppers:
            msg = f"current pepper id {current} is not configured"
            raise ValueError(msg)
        for pepper_id, value in peppers.items():
            if len(value) < MIN_PEPPER_BYTES:
                msg = f"pepper {pepper_id} is shorter than {MIN_PEPPER_BYTES} bytes"
                raise ValueError(msg)
        self._peppers = dict(peppers)
        self.current = current

    @classmethod
    def from_json(cls, text: str, current: int) -> Peppers:
        try:
            raw = json.loads(text)
            peppers = {int(k): base64.b64decode(v, validate=True) for k, v in raw.items()}
        except (ValueError, TypeError, binascii.Error) as error:
            msg = "NEXUS_KEY_PEPPERS must be a JSON object of base64 values"
            raise ValueError(msg) from error
        return cls(peppers, current)

    def digest(self, pepper_id: int, secret: str) -> bytes | None:
        pepper = self._peppers.get(pepper_id)
        if pepper is None:
            return None
        return hmac.new(pepper, secret.encode("ascii"), hashlib.sha256).digest()

    def __repr__(self) -> str:
        return f"Peppers(ids={sorted(self._peppers)}, current={self.current})"


def parse_key(text: str, *, admin: bool = False) -> ParsedKey:
    match = (ADMIN_PATTERN if admin else KEY_PATTERN).fullmatch(text)
    if match is None:
        raise InvalidKeyFormatError
    return ParsedKey(env=match.group(1), prefix=match.group(2), secret=match.group(3))


def issue_key(env: str, peppers: Peppers, *, admin: bool = False) -> IssuedKey:
    prefix = secrets.token_hex(8)
    secret = base64.urlsafe_b64encode(secrets.token_bytes(SECRET_BYTES)).decode("ascii")
    secret = secret.rstrip("=")
    digest = peppers.digest(peppers.current, secret)
    if digest is None:  # pragma: no cover - Peppers guarantees the current id exists
        msg = "current pepper missing"
        raise RuntimeError(msg)
    plaintext = f"{'nxa' if admin else 'nx'}-{env}-{prefix}-{secret}"
    parse_key(plaintext, admin=admin)  # the format is a contract; fail loudly if it drifts
    return IssuedKey(plaintext=plaintext, prefix=prefix, hash=digest, pepper_id=peppers.current)


def verify_secret(peppers: Peppers, pepper_id: int, secret: str, stored: bytes) -> bool:
    digest = peppers.digest(pepper_id, secret)
    if digest is None:
        return False
    return hmac.compare_digest(digest, stored)
