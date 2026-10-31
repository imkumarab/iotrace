"""Login for the dashboard: password hashing, the local user file, LDAP, signed
session tokens and brute-force lockout. Standard library only, except optional ldap3.

Users file (JSON, written by `iotrace-users`, read live by the API):

    {"users": {"alice": {"role": "admin", "hash": "pbkdf2_sha256$600000$...", "created": 1730...}}}
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path

from .config import Settings

PBKDF2_ITERATIONS = 600_000          # OWASP 2023 guidance for PBKDF2-HMAC-SHA256
USERNAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
ROLES = ("admin", "user")


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ---------------------------------------------------------------- passwords
def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, dk = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), int(iters))
        return hmac.compare_digest(got, _unb64(dk))
    except (ValueError, TypeError):
        return False


_DUMMY = None


def _burn_time(password: str) -> None:
    """Same cost as a real check, so unknown usernames are not revealed by timing."""
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password("not-a-real-password")
    verify_password(password, _DUMMY)


def valid_username(name: str) -> bool:
    return bool(USERNAME_RE.match(name or ""))


# ---------------------------------------------------------------- users
@dataclass(frozen=True)
class User:
    name: str
    role: str                # "admin" | "user"
    source: str = "local"    # "local" | "ldap" | "none"
    fp: str = ""             # fingerprint of the password hash; changes revoke sessions

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def to_dict(self) -> dict:
        return {"name": self.name, "role": self.role, "source": self.source}


class UserStore:
    """The local users file. Re-read when it changes, so CLI edits apply without restart."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._users: dict[str, dict] = {}

    def _load(self) -> dict[str, dict]:
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime
            except FileNotFoundError:
                self._mtime, self._users = None, {}
                return self._users
            if mtime != self._mtime:
                data = json.loads(self.path.read_text() or "{}")
                self._users, self._mtime = dict(data.get("users", {})), mtime
            return self._users

    def get(self, name: str) -> dict | None:
        return self._load().get(name)

    def all(self) -> dict[str, dict]:
        return dict(self._load())

    @staticmethod
    def fingerprint(rec: dict) -> str:
        return hashlib.sha256(rec.get("hash", "").encode()).hexdigest()[:16]

    def set(self, name: str, password: str | None = None, role: str | None = None,
            iterations: int = PBKDF2_ITERATIONS) -> None:
        if not valid_username(name):
            raise ValueError(f"invalid username {name!r}")
        if role is not None and role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}")
        users = self.all()
        rec = dict(users.get(name) or {"role": "user", "created": int(time.time())})
        if password is not None:
            if len(password) < 8:
                raise ValueError("password must be at least 8 characters")
            rec["hash"] = hash_password(password, iterations)
        if "hash" not in rec:
            raise ValueError("a new user needs a password")
        if role is not None:
            rec["role"] = role
        users[name] = rec
        self._write(users)

    def delete(self, name: str) -> bool:
        users = self.all()
        if users.pop(name, None) is None:
            return False
        self._write(users)
        return True

    def _write(self, users: dict) -> None:
        """Atomic replace; new files are 0640 and keep the old file's group (the API's)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        old = self.path.stat() if self.path.exists() else None
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        with os.fdopen(fd, "w") as f:
            json.dump({"users": users}, f, indent=2, sort_keys=True)
        if old is not None:
            os.chmod(tmp, old.st_mode & 0o777)
            if hasattr(os, "chown") and os.geteuid() == 0:
                os.chown(tmp, old.st_uid, old.st_gid)
        os.replace(tmp, self.path)
        with self._lock:
            self._mtime = None


# ---------------------------------------------------------------- LDAP
class LDAPAuth:
    """Simple bind as the user. Admin if listed in admin_users or a member of ldap_admin_group."""

    def __init__(self, s: Settings, connect=None):
        self.s = s
        # connect(user_dn, password) -> unbound ldap3 Connection; tests inject a mock.
        self._connect = connect or self._default_connect

    def _default_connect(self, user_dn: str, password: str):
        import ldap3
        server = ldap3.Server(self.s.ldap_url, connect_timeout=5)
        conn = ldap3.Connection(server, user=user_dn, password=password,
                                raise_exceptions=False, receive_timeout=10)
        if self.s.ldap_start_tls:
            conn.start_tls()
        return conn

    def authenticate(self, username: str, password: str) -> str | None:
        # An empty password is an *anonymous* bind in LDAP and would always succeed.
        if not password or not valid_username(username):
            return None
        if not self.s.ldap_url and self._connect == self._default_connect:
            return None
        from ldap3.utils.conv import escape_filter_chars
        from ldap3.utils.dn import escape_rdn
        dn = self.s.ldap_user_dn.format(username=escape_rdn(username))
        try:
            conn = self._connect(dn, password)
            if not conn.bind():
                return None
            role = "admin" if username in admin_set(self.s) else "user"
            if role == "user" and self.s.ldap_admin_group:
                f = (f"(|(member={escape_filter_chars(dn)})(uniqueMember={escape_filter_chars(dn)})"
                     f"(memberUid={escape_filter_chars(username)}))")
                conn.search(self.s.ldap_admin_group, f, search_scope="BASE", attributes=[])
                if conn.entries:
                    role = "admin"
            conn.unbind()
            return role
        except Exception:
            return None


def admin_set(s: Settings) -> set[str]:
    return {a.strip() for a in s.admin_users.split(",") if a.strip()}


# ---------------------------------------------------------------- sessions
class Sessions:
    """Stateless HMAC-signed tokens: base64(json payload) "." base64(signature)."""

    def __init__(self, secret: bytes, hours: float = 12.0):
        self.secret, self.ttl = secret, int(hours * 3600)

    def _sig(self, body: str) -> str:
        return _b64(hmac.new(self.secret, body.encode(), hashlib.sha256).digest())

    def issue(self, user: User, now: float | None = None) -> str:
        now = time.time() if now is None else now
        body = _b64(json.dumps({"u": user.name, "r": user.role, "s": user.source,
                                "f": user.fp, "exp": int(now) + self.ttl},
                               separators=(",", ":")).encode())
        return f"{body}.{self._sig(body)}"

    def read(self, token: str | None, now: float | None = None) -> dict | None:
        if not token or token.count(".") != 1:
            return None
        body, sig = token.split(".")
        if not hmac.compare_digest(sig, self._sig(body)):
            return None
        try:
            data = json.loads(_unb64(body))
        except ValueError:
            return None
        now = time.time() if now is None else now
        return data if data.get("exp", 0) > now else None


def load_secret(s: Settings) -> bytes:
    if s.secret_key:
        return s.secret_key.encode()
    # No configured key: sessions only survive until restart. Fine for development.
    return secrets.token_bytes(32)


# ---------------------------------------------------------------- lockout
class LoginLimiter:
    """At most `max_failures` failed logins per key (IP or username) per `window_s`."""

    def __init__(self, max_failures: int = 5, window_s: int = 900):
        self.max, self.window = max_failures, window_s
        self._fail: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def locked_for(self, keys: list[str], now: float | None = None) -> int:
        now = time.time() if now is None else now
        wait = 0
        with self._lock:
            for k in keys:
                dq = self._fail[k]
                while dq and dq[0] <= now - self.window:
                    dq.popleft()
                if len(dq) >= self.max:
                    wait = max(wait, int(dq[0] + self.window - now) + 1)
        return wait

    def failed(self, keys: list[str], now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            for k in keys:
                self._fail[k].append(now)

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._fail.pop(key, None)


# ---------------------------------------------------------------- the whole thing
class Authenticator:
    def __init__(self, s: Settings, store: UserStore | None = None, ldap: LDAPAuth | None = None):
        self.s = s
        self.store = store or UserStore(s.users_file)
        self.ldap = ldap or (LDAPAuth(s) if s.auth == "ldap" else None)
        self.sessions = Sessions(load_secret(s), s.session_hours)
        self.limiter = LoginLimiter()

    @property
    def enabled(self) -> bool:
        return self.s.auth != "none"

    def login(self, username: str, password: str) -> User | None:
        username = (username or "").strip()
        if not valid_username(username) or not password:
            _burn_time(password or "x")
            return None
        rec = self.store.get(username)
        if rec is not None:   # a local account wins; its password is the only one accepted
            if verify_password(password, rec.get("hash", "")):
                return User(username, rec.get("role", "user"), "local", UserStore.fingerprint(rec))
            return None
        if self.ldap is not None:
            role = self.ldap.authenticate(username, password)
            return User(username, role, "ldap") if role else None
        _burn_time(password)
        return None

    def validate(self, token: str | None) -> User | None:
        """Session -> current user. Local users are re-checked on every request, so
        deleting a user or changing their password or role takes effect at once."""
        data = self.sessions.read(token)
        if not data:
            return None
        if data.get("s") == "local":
            rec = self.store.get(data["u"])
            if not rec or UserStore.fingerprint(rec) != data.get("f"):
                return None
            return User(data["u"], rec.get("role", "user"), "local", data["f"])
        if data.get("s") == "ldap" and self.s.auth == "ldap":
            role = "admin" if data["u"] in admin_set(self.s) else data.get("r", "user")
            return User(data["u"], role, "ldap")
        return None
