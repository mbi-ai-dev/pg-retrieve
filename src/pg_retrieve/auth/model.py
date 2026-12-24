"""Principals, roles, patterns and effective rights (docs/spec.md 1.2, 1.5, 1.7).

Pure functions: no database, so the rules can be tested on their own.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum

TOKEN_PREFIX = "pgr_"
_TOKEN = re.compile(r"^pgr_[A-Za-z0-9_-]{43}$")
COLLECTION_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$")
LOCAL_SUBJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]*$")
RESERVED_SEGMENTS = frozenset({"grants", "documents", "index", "lexicons", "profiles", "diff"})


def valid_collection_name(name: str) -> bool:
    """Segments joined by `/`, none of them a word the API puts after a collection."""
    return bool(COLLECTION_NAME.match(name)) and not RESERVED_SEGMENTS.intersection(name.split("/"))


@dataclass(frozen=True)
class Membership:
    """A group of a principal, the source it came from, and when it was last confirmed
    (None: always known, as for the static source) (1.4)."""

    name: str
    source: str
    confirmed_at: datetime | None = None


class Role(IntEnum):
    """Ordered: admin implies write implies read (1.2)."""

    READ = 1
    WRITE = 2
    ADMIN = 3

    @classmethod
    def parse(cls, value: str) -> Role:
        try:
            return cls[value.upper()]
        except KeyError:
            raise ValueError(f"unknown role {value!r}") from None

    def __str__(self) -> str:
        return self.name.lower()


# tokens -------------------------------------------------------------------------------


def new_token() -> str:
    """`pgr_` and 32 random bytes in URL-safe base64 without padding (43 characters)."""
    raw = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    return TOKEN_PREFIX + raw


def looks_like_token(value: str) -> bool:
    return bool(_TOKEN.match(value))


def token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


# patterns ------------------------------------------------------------------------------


def valid_pattern(pattern: str) -> bool:
    """A collection name, or a name prefix followed by `/*` (1.7)."""
    if pattern.endswith("/*"):
        return bool(COLLECTION_NAME.match(pattern[:-2]))
    return bool(COLLECTION_NAME.match(pattern))


def matches(pattern: str, name: str) -> bool:
    """`delphi/*` matches every collection below `delphi/`, not `delphi` itself."""
    if pattern.endswith("/*"):
        return name.startswith(pattern[:-1])
    return name == pattern


# callers and rights --------------------------------------------------------------------


@dataclass(frozen=True)
class Grant:
    id: int
    subject_kind: str  # principal or group
    subject: str
    pattern: str
    role: Role


@dataclass(frozen=True)
class Caller:
    """The principal behind a request, as its token allows it to act.

    `token_id` is None for an OIDC token, which is not stored (1.12).
    """

    principal_id: int
    subject: str
    groups: frozenset[str]
    token_id: int | None
    token_label: str
    role_ceiling: Role | None
    collection_pattern: str | None
    listed_admin: bool  # the subject or a group is in auth.admins
    memberships: tuple[Membership, ...] = ()
    issuer: str | None = None  # the OIDC issuer of the principal, for group lookups
    username: str | None = None  # the user name those lookups use (1.12)
    full_text: bool = False  # the token may read restricted text in full (1.13)
    agent_token_id: int | None = None  # a valid full_text token of X-PGR-Agent-Token (1.13)

    @property
    def reads_full_text(self) -> bool:
        """Through its own token or an agent's; a role on the collection counts apart."""
        return self.full_text or self.agent_token_id is not None

    @property
    def restricted(self) -> bool:
        return self.role_ceiling is not None or self.collection_pattern is not None

    @property
    def service_admin(self) -> bool:
        """Only through an unrestricted token (1.7)."""
        return self.listed_admin and not self.restricted

    def holds(self, grant: Grant) -> bool:
        if grant.subject_kind == "principal":
            return grant.subject == self.subject
        return grant.subject in self.groups

    def role_on(self, collection: str, grants: Iterable[Grant]) -> Role | None:
        """The effective role on one collection, or None when it is invisible."""
        if self.collection_pattern is not None and not matches(self.collection_pattern, collection):
            return None
        if self.service_admin:
            role: Role | None = Role.ADMIN
        else:
            held = [g.role for g in grants if self.holds(g) and matches(g.pattern, collection)]
            role = max(held) if held else None
        if role is not None and self.role_ceiling is not None:
            role = min(role, self.role_ceiling)
        return role


def listed_admin(subject: str, groups: Iterable[str], admins: Iterable[str]) -> bool:
    admin_set = set(admins)
    return subject in admin_set or bool(admin_set.intersection(groups))
