"""Which person a shared app says it is acting for (docs/design/SIGNED_NAMES.md).

A service App has one key for everybody. The owner may let one such App name the person behind a request with a
signed token. The name is written beside a finished file as its maker, and used for nothing else: it is not a sign-in,
and gives the request no plan, no saved words and no right to read anything.
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from authlib.jose import JsonWebToken
from authlib.jose.errors import JoseError

from gateway import admin_store, log_scrub, secret_store
from gateway.strict_yaml import safe_load_strict

_LOG = logging.getLogger(__name__)
_FILE = Path(__file__).resolve().parents[1] / "registry" / "signed_names.yml"
_ALGORITHMS = frozenset({"HS256", "HS384", "HS512"})  # a shared secret signs; no other kind of key is accepted
_CLOCK_LEEWAY_S = 60
_LONGEST_TOKEN = 4096
_CHANGE = threading.Lock()  # the setting and its secret are two writes: one change at a time (one process serves)


@dataclass(frozen=True)
class Program:
    id: str
    label: str
    needs: str
    header: str
    algorithm: str
    issuer: str
    email_claim: str
    longest_life_s: int
    settings: Mapping[str, str]

    def __post_init__(self) -> None:
        words = (self.label, self.needs, self.header, self.issuer, self.email_claim)
        if not all(isinstance(word, str) and word for word in words) or self.algorithm not in _ALGORITHMS:
            raise ValueError(f"signed_names.yml: '{self.id}' is not a complete program")
        if type(self.longest_life_s) is not int or self.longest_life_s < 1:
            raise ValueError(f"signed_names.yml: '{self.id}' needs a longest_life_s in seconds")
        if not all(isinstance(value, str) for value in self.settings.values()):
            raise ValueError(f"signed_names.yml: '{self.id}' has a setting that is not text")


@lru_cache(maxsize=1)
def programs() -> dict[str, Program]:
    rows = safe_load_strict(_FILE.read_text(encoding="utf-8"))["programs"]
    return {str(key): Program(id=str(key), **row) for key, row in rows.items()}


@lru_cache(maxsize=1)
def header_names() -> frozenset[str]:
    """The headers, in lower case, that carry a signed name. They are credentials: never pass one on or keep one."""
    return frozenset(program.header.lower() for program in programs().values())


def _secret_id(app_id: str) -> str:
    return f"app-signed-names:{app_id}"


def turn_on(app_id: str, program_id: str, *, created_by: str | None, session: Any = None, path: Path) -> dict[str, str]:
    """Let this App name people, with a new secret. Returns the settings to copy into the App, shown this once."""
    program = programs().get(program_id)
    if program is None:
        raise ValueError("Pick one of the programs that can sign a name.")
    secret = secrets.token_urlsafe(32)
    # Off, then the new secret, then on: a stop in between leaves the App unable to name anyone, never on an old secret.
    with _CHANGE:
        admin_store.set_app_signed_names(app_id, None, created_by=created_by, session=session, path=path)
        secret_store.put_provider_secret(_secret_id(app_id), secret, db_path=path, keep_suffix=False, session=session)
        admin_store.set_app_signed_names(app_id, program_id, created_by=created_by, session=session, path=path)
    return {name: value.replace("{secret}", secret) for name, value in program.settings.items()}


def turn_off(app_id: str, *, session: Any = None, path: Path) -> None:
    with _CHANGE:
        admin_store.set_app_signed_names(app_id, None, created_by=None, session=session, path=path)
        secret_store.delete_provider_secret(_secret_id(app_id), db_path=path, session=session)


def _email(token: str, program: Program, secret: str, now: float) -> str | None:
    """The email in a token that this program signed with this secret and that is good now."""
    claims = JsonWebToken([program.algorithm]).decode(token, secret)
    issued, expires = claims.get("iat"), claims.get("exp")
    starts = claims.get("nbf", issued)
    if any(type(at) not in (int, float) for at in (issued, starts, expires)) or claims.get("iss") != program.issuer:
        return None
    if not max(issued, starts) - _CLOCK_LEEWAY_S <= now < expires + _CLOCK_LEEWAY_S or expires - issued > program.longest_life_s:
        return None
    email = claims.get(program.email_claim)
    return email if isinstance(email, str) and email.strip() else None


def person_named(app_id: str, headers: Any, *, path: Path, now: float | None = None) -> str | None:
    """The person this App says the request is for, or None. Never raises: a bad name must not stop a request.

    ``headers`` is the request's own headers (``getlist``). The caller has checked that the key is a service App's.
    """
    try:
        if not any(name in headers for name in header_names()):
            return None
        program = programs().get(admin_store.app_signed_names(app_id, path=path) or "")
        if program is None:
            return None
        tokens: Sequence[str] = headers.getlist(program.header)
        if len(tokens) != 1 or len(tokens[0]) > _LONGEST_TOKEN:
            return None
        secret = secret_store.get_provider_secret(_secret_id(app_id), db_path=path)
        log_scrub.remember(secret, log_scrub.secret_source(_secret_id(app_id)))
        email = _email(tokens[0], program, secret, time.time() if now is None else now)
        return admin_store.only_active_person_with_email(email, path=path) if email else None
    except (JoseError, ValueError, TypeError, KeyError):
        return None
    except Exception as error:  # the store or the secret could not be read: say so, without the token
        _LOG.warning("a signed name could not be checked: %s", type(error).__name__)
        return None
