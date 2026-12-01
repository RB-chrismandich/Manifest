"""Who may call the bridge: static bearer tokens and a one-owner OAuth server.

Two ways in, both checked on every MCP request:

Static bearer tokens
    For CLI clients that send a fixed ``Authorization`` header (Codex's
    ``bearer_token_env_var``, Gemini CLI and Antigravity headers). Made with
    ``manifest board bridge token``, printed once, stored only as a hash.

OAuth 2.1 (authorization code + PKCE S256, public clients)
    For clients that require OAuth (ChatGPT, Claude.ai custom connectors).
    Clients register dynamically (RFC 7591) with redirect URIs from an
    allowlist. The authorize page asks for the owner's passphrase, which is
    stored as a scrypt hash; there are no other users. Codes last five
    minutes and work once; access tokens last an hour; refresh tokens rotate,
    and reusing a rotated one revokes the whole grant.

Everything lives in one 0600 JSON file under the XDG state dir. Tokens and
codes are stored as SHA-256 hashes, never in the clear.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import stat
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from manifest_agent.board.bridge_tools import READ, WRITE
from manifest_agent.board.locking import exclusive
from manifest_agent.paths import xdg_paths

CODE_SECONDS = 300
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 30 * 24 * 3600
MAX_CLIENTS = 50  # registered clients kept; new ones are refused beyond it
MAX_PENDING = 10  # clients registered but never signed in to
PENDING_SECONDS = 3600  # a client never signed in to is dropped after this
REGISTRATIONS_PER_WINDOW = 10
REGISTRATION_WINDOW = 600
BUSY = "temporarily_unavailable"  # OAuth error code for a refused registration
FAILED_LOGINS = 5
LOCKOUT_SECONDS = 600
HASHING_AT_ONCE = 2  # scrypt runs at a time; each uses about 16 MiB
SCOPES = (READ, WRITE)
DEFAULT_REDIRECTS = (
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://claude.ai/api/mcp/auth_callback",
)
_SCRYPT = {"n": 2**14, "r": 8, "p": 1}


class AuthError(ValueError):
    """An OAuth request the server refuses; ``code`` is the OAuth error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def bridge_state_path(env: dict[str, str] | None = None) -> Path:
    return xdg_paths(env).state / "bridge.json"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def parse_scopes(text: str | Iterable[str]) -> frozenset[str]:
    words = text.split() if isinstance(text, str) else list(text)
    return frozenset(word for word in words if word in SCOPES)


def pkce_ok(verifier: str, challenge: str) -> bool:
    if not 43 <= len(verifier) <= 128:
        return False
    raw = hashlib.sha256(verifier.encode("ascii", "replace")).digest()
    expected = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(expected, challenge)


def redirect_allowed(uri: str, allowlist: Iterable[str], loopback: bool) -> bool:
    """Exact match against the allowlist, or a loopback URI if allowed."""
    if uri in set(allowlist):
        return True
    if not loopback:
        return False
    for prefix in ("http://127.0.0.1:", "http://localhost:", "http://[::1]:"):
        if uri.startswith(prefix):
            port = uri[len(prefix) :].split("/", 1)[0]
            return port.isdigit()
    return False


@dataclass(frozen=True)
class Grant:
    """What a valid token allows."""

    scopes: frozenset[str]
    via: str  # "static" or an OAuth client id


class BridgeStore:
    """The bridge's persistent auth state: static tokens, clients, grants."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or bridge_state_path()
        self._mutex = threading.Lock()

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        if os.name != "nt" and self.path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise PermissionError(f"{self.path} is readable by others; chmod 600 it")
        return json.loads(self.path.read_text("utf-8") or "{}")

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, sort_keys=True)
        os.replace(tmp, self.path)

    def update(self, change: Callable[[dict[str, Any]], Any]) -> Any:
        """Apply ``change`` to the state under a thread and file lock."""
        with self._mutex, exclusive(self.path.with_suffix(".lock"), timeout=5.0):
            data = self._load()
            result = change(data)
            self._prune(data, time.time())
            self._save(data)
            return result

    def read(self) -> dict[str, Any]:
        return self._load()

    @staticmethod
    def _prune(data: dict[str, Any], now: float) -> None:
        for kind in ("codes", "access", "refresh"):
            rows = data.get(kind, {})
            for key in [k for k, row in rows.items() if row["expires"] < now]:
                del rows[key]
        clients = data.get("clients", {})
        stale = [
            cid
            for cid, row in clients.items()
            if not row.get("established") and now - row["created"] > PENDING_SECONDS
        ]
        for cid in stale:  # never a client the owner has signed in to
            del clients[cid]
        data["registrations"] = [
            at for at in data.get("registrations", []) if now - at < REGISTRATION_WINDOW
        ]


# -- owner secrets ------------------------------------------------------------


def new_static_token(store: BridgeStore, read_only: bool = False) -> str:
    token = "mbs_" + secrets.token_urlsafe(32)
    scopes = [READ] if read_only else list(SCOPES)

    def change(data: dict[str, Any]) -> None:
        data.setdefault("static", {})[_digest(token)] = {
            "scopes": scopes,
            "created": time.time(),
        }

    store.update(change)
    return token


def set_passphrase(store: BridgeStore, passphrase: str) -> None:
    if len(passphrase) < 12:
        raise ValueError("use a passphrase of at least 12 characters")
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, **_SCRYPT)

    def change(data: dict[str, Any]) -> None:
        data["owner"] = {"salt": salt.hex(), "hash": key.hex(), **_SCRYPT}

    store.update(change)


def passphrase_ok(store: BridgeStore, passphrase: str) -> bool:
    owner = store.read().get("owner")
    if not owner:
        return False
    params = {k: owner[k] for k in ("n", "r", "p")}
    salt = bytes.fromhex(owner["salt"])
    key = hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, **params)
    return hmac.compare_digest(key.hex(), owner["hash"])


def revoke_all(store: BridgeStore) -> None:
    def change(data: dict[str, Any]) -> None:
        for kind in ("static", "clients", "codes", "access", "refresh"):
            data.pop(kind, None)

    store.update(change)


def has_auth(store: BridgeStore, oauth: bool) -> bool:
    data = store.read()
    return bool(data.get("static")) or (oauth and bool(data.get("owner")))


# -- checking a request ---------------------------------------------------------


def check_bearer(store: BridgeStore, header: str) -> Grant | None:
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    key, data, now = _digest(token.strip()), store.read(), time.time()
    if key in data.get("static", {}):
        return Grant(parse_scopes(data["static"][key]["scopes"]), "static")
    row = data.get("access", {}).get(key)
    if row and row["expires"] > now:
        return Grant(parse_scopes(row["scopes"]), row["client_id"])
    return None


# -- OAuth flows ----------------------------------------------------------------


def register_client(
    store: BridgeStore, meta: dict[str, Any], allowlist: Iterable[str], loopback: bool
) -> dict[str, Any]:
    """RFC 7591 registration for a public client."""
    uris = meta.get("redirect_uris")
    if (
        not isinstance(uris, list)
        or not uris
        or not all(isinstance(u, str) for u in uris)
    ):
        raise AuthError("invalid_redirect_uri", "redirect_uris must be a list of URIs")
    allowlist = tuple(allowlist)
    for uri in uris:
        if not redirect_allowed(uri, allowlist, loopback):
            raise AuthError("invalid_redirect_uri", f"redirect URI not allowed: {uri}")
    method = meta.get("token_endpoint_auth_method", "none")
    if method != "none":
        raise AuthError("invalid_client_metadata", "only public clients (none)")
    name = str(meta.get("client_name") or "unnamed client")[:80]
    client = {
        "client_id": "mbc_" + secrets.token_urlsafe(16),
        "client_name": name,
        "redirect_uris": uris,
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "client_id_issued_at": int(time.time()),
    }

    def change(data: dict[str, Any]) -> None:
        _admit(data, time.time())
        data.setdefault("clients", {})[client["client_id"]] = {
            **client,
            "created": time.time(),
        }

    store.update(change)
    return client


def _admit(data: dict[str, Any], now: float) -> None:
    """Refuse a registration over the limits; nothing is evicted to make room.

    Registration is anonymous, so a flood can only use up the slots for new,
    never-signed-in clients for an hour. A client becomes established once
    the owner signs in through it, and established clients are never removed
    by registrations, only by ``manifest board bridge revoke --all``.
    """
    clients = data.get("clients", {})
    recent = [
        at for at in data.get("registrations", []) if now - at < REGISTRATION_WINDOW
    ]
    pending = [row for row in clients.values() if not row.get("established")]
    if len(recent) >= REGISTRATIONS_PER_WINDOW:
        raise AuthError(BUSY, "too many registrations; try again later")
    if len(pending) >= MAX_PENDING or len(clients) >= MAX_CLIENTS:
        raise AuthError(BUSY, "no room for another client; try again later")
    data["registrations"] = [*recent, now]


def find_client(store: BridgeStore, client_id: str) -> dict[str, Any] | None:
    return store.read().get("clients", {}).get(client_id)


@dataclass(frozen=True)
class CodeRequest:
    client_id: str
    redirect_uri: str
    challenge: str
    scope: str
    resource: str


def issue_code(store: BridgeStore, request: CodeRequest) -> str:
    code = "mba_" + secrets.token_urlsafe(24)
    row = {**request.__dict__, "expires": time.time() + CODE_SECONDS}

    def change(data: dict[str, Any]) -> None:
        data.setdefault("codes", {})[_digest(code)] = row
        client = data.get("clients", {}).get(request.client_id)
        if client is not None:
            client["established"] = True  # the owner signed in through it

    store.update(change)
    return code


def _tokens(
    data: dict[str, Any], client_id: str, scopes: list[str], family: str
) -> dict:
    now = time.time()
    access = "mbt_" + secrets.token_urlsafe(32)
    refresh = "mbr_" + secrets.token_urlsafe(32)
    base = {"client_id": client_id, "scopes": scopes, "family": family}
    data.setdefault("access", {})[_digest(access)] = {
        **base,
        "expires": now + ACCESS_SECONDS,
    }
    data.setdefault("refresh", {})[_digest(refresh)] = {
        **base,
        "expires": now + REFRESH_SECONDS,
    }
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_SECONDS,
        "refresh_token": refresh,
        "scope": " ".join(scopes),
    }


def _revoke_family(data: dict[str, Any], family: str) -> None:
    for kind in ("access", "refresh"):
        rows = data.get(kind, {})
        for key in [k for k, row in rows.items() if row.get("family") == family]:
            del rows[key]


def redeem_code(store: BridgeStore, form: dict[str, str], resource: str) -> dict:
    """The authorization_code grant: code + PKCE verifier for tokens.

    The code is used up by the first attempt, right or wrong.
    """

    def change(data: dict[str, Any]) -> dict | AuthError:
        row = data.get("codes", {}).pop(_digest(form.get("code", "")), None)
        if row is None or row["expires"] < time.time():
            return AuthError("invalid_grant", "unknown or expired code")
        if form.get("client_id") != row["client_id"]:
            return AuthError("invalid_grant", "code was issued to another client")
        if form.get("redirect_uri") != row["redirect_uri"]:
            return AuthError("invalid_grant", "redirect_uri does not match")
        if not pkce_ok(form.get("code_verifier", ""), row["challenge"]):
            return AuthError("invalid_grant", "PKCE verification failed")
        if form.get("resource", resource) != resource:
            return AuthError("invalid_target", "token is only for this server")
        scopes = sorted(parse_scopes(row["scope"])) or [READ]
        return _tokens(data, row["client_id"], scopes, secrets.token_hex(8))

    return _raise_after(store.update(change))


def refresh_tokens(store: BridgeStore, form: dict[str, str], resource: str) -> dict:
    """The refresh_token grant, with rotation and reuse detection."""

    def change(data: dict[str, Any]) -> dict | AuthError:
        key = _digest(form.get("refresh_token", ""))
        row = data.get("refresh", {}).pop(key, None)
        used = data.setdefault("used_refresh", {})
        if row is None:
            family = used.pop(key, None)
            if family:  # a rotated token came back: assume it leaked
                _revoke_family(data, family)
            return AuthError("invalid_grant", "unknown or expired refresh token")
        if row["expires"] < time.time() or form.get("client_id") != row["client_id"]:
            return AuthError("invalid_grant", "refresh token not valid for this client")
        if form.get("resource", resource) != resource:
            return AuthError("invalid_target", "token is only for this server")
        used[key] = row["family"]
        _trim(used)
        return _tokens(data, row["client_id"], row["scopes"], row["family"])

    return _raise_after(store.update(change))


def _raise_after(outcome: dict | AuthError) -> dict:
    """Raise a refusal only after the state was saved, so a used code or a
    revoked grant stays used or revoked."""
    if isinstance(outcome, AuthError):
        raise outcome
    return outcome


def _trim(used: dict[str, str], limit: int = 500) -> None:
    for key in list(used)[: max(0, len(used) - limit)]:
        del used[key]


# -- sign-in attempts -------------------------------------------------------------


class LoginGate:
    """At most ``FAILED_LOGINS`` wrong passphrases per ``LOCKOUT_SECONDS``.

    A sign-in reserves one attempt under a lock before its passphrase is
    hashed, so concurrent requests cannot all pass the check before any
    failure is recorded: failures plus attempts in flight never exceed the
    limit. A correct passphrase gives its reservation back. Hashing itself
    is limited to ``HASHING_AT_ONCE`` threads, which bounds scrypt's memory.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hashing = threading.BoundedSemaphore(HASHING_AT_ONCE)
        self._failures: deque[float] = deque()
        self._in_flight = 0

    def check(self, verify: Callable[[], bool]) -> bool | None:
        """``verify()``'s answer, or None when sign-in is locked."""
        with self._lock:
            now = time.time()
            while self._failures and now - self._failures[0] > LOCKOUT_SECONDS:
                self._failures.popleft()
            if len(self._failures) + self._in_flight >= FAILED_LOGINS:
                return None
            self._in_flight += 1
        ok = False
        try:
            with self._hashing:
                ok = bool(verify())
        finally:
            with self._lock:
                self._in_flight -= 1
                if not ok:
                    self._failures.append(time.time())
        return ok
