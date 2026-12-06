"""Prototype login: PBKDF2 password hashes and HMAC-signed bearer tokens (no external identity provider)."""

import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass, field

from app.core.config import get_settings

TOKEN_TTL_SECONDS = 12 * 3600
_ITERATIONS = 120_000


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _ITERATIONS)
    return f"pbkdf2${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_hex, digest_hex = stored.split("$")
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), _ITERATIONS)
    return hmac.compare_digest(digest.hex(), digest_hex)


def _secret() -> bytes:
    settings = get_settings()
    # AUTH_SECRET in production; locally a key derived from the database URL (which holds the DB password).
    return (settings.auth_secret or hashlib.sha256(f"wl-auth|{settings.database_url}".encode()).hexdigest()).encode()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass
class Principal:
    username: str
    name: str
    roles: list[str] = field(default_factory=list)
    title: str = ""
    mechanic_code: str | None = None
    dealership: str | None = None  # dealership code for showroom and mechanic users
    supplier: str | None = None  # supplier code for supplier users

    @property
    def role(self) -> str:
        return self.roles[0] if self.roles else ""

    def to_dict(self) -> dict:
        return {"username": self.username, "name": self.name, "role": self.role, "roles": self.roles,
                "title": self.title, "mechanic_code": self.mechanic_code,
                "dealership": self.dealership, "supplier": self.supplier}


def issue_token(p: Principal, ttl: int = TOKEN_TTL_SECONDS) -> str:
    body = _b64(json.dumps({"sub": p.username, "name": p.name, "roles": p.roles, "title": p.title,
                            "mech": p.mechanic_code, "dl": p.dealership, "sp": p.supplier, "exp": int(time.time()) + ttl}).encode())
    sig = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def read_token(token: str | None) -> Principal | None:
    if not token or "." not in token:
        return None
    body, sig = token.rsplit(".", 1)
    expected = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(_unb64(body))
    except ValueError:
        return None
    if data.get("exp", 0) < time.time():
        return None
    return Principal(data["sub"], data.get("name", data["sub"]), list(data.get("roles", [])), data.get("title", ""), data.get("mech"),
                     data.get("dl"), data.get("sp"))
