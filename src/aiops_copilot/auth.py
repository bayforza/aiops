"""Login for the UI and API: local users and LDAP / Active Directory, with signed session cookies.

- Local users: ``auth.users`` with a scrypt hash from ``aiops-copilot hash-password`` (no clear text in
  the config).
- LDAP / Active Directory: the user binds with their own password; ``memberOf`` groups map to roles
  through ``auth.ldap.group_roles``. Needs ``pip install 'aiops-copilot[ldap]'`` (ldap3).
- Roles: viewer (read), operator (rate, acknowledge, resolve, mark a fix applied), admin (everything).
- The session is an HMAC-signed cookie (HttpOnly, SameSite=Strict); the key comes from the environment
  variable named in ``auth.session_secret_env``. No server-side session store is needed, so several
  replicas work behind one Service.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass

from .config import AuthConfig, LDAPConfig

log = logging.getLogger("aiops.auth")

ROLES = {"viewer": 0, "operator": 1, "admin": 2}
COOKIE = "aiops_session"


def hash_password(password: str, *, n: int = 2**14, r: int = 8, p: int = 1) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(base64.b64decode(dk)))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


@dataclass
class User:
    username: str
    role: str
    source: str  # local | ldap

    def can(self, role: str) -> bool:
        return ROLES[self.role] >= ROLES[role]


class AuthError(Exception):
    pass


def _ldap_escape(value: str) -> str:
    out = []
    for ch in value:
        if ch in "\\*()\0":
            out.append(f"\\{ord(ch):02x}")
        else:
            out.append(ch)
    return "".join(out)


class LDAPAuthenticator:
    def __init__(self, cfg: LDAPConfig):
        self.cfg = cfg

    def _server(self):
        import ssl  # noqa: PLC0415

        import ldap3  # noqa: PLC0415 - optional dependency

        tls = ldap3.Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=self.cfg.ca_file) if (
            self.cfg.url.startswith("ldaps://") or self.cfg.start_tls) else None
        return ldap3, ldap3.Server(self.cfg.url, use_ssl=self.cfg.url.startswith("ldaps://"), tls=tls,
                                   connect_timeout=5)

    def _connect(self, ldap3, server, dn: str, password: str):
        """One connection (tests replace this with ldap3's offline mock)."""
        return ldap3.Connection(server, dn, password, auto_bind=False, receive_timeout=10)

    def role_for(self, groups: list[str]) -> str | None:
        best = None
        wanted = {k.lower(): v for k, v in self.cfg.group_roles.items()}
        for g in groups:
            g_l = g.lower()
            cn = g_l.split(",", 1)[0].removeprefix("cn=")
            role = wanted.get(g_l) or wanted.get(cn)
            if role and (best is None or ROLES[role] > ROLES[best]):
                best = role
        return best or self.cfg.default_role

    def authenticate(self, username: str, password: str) -> User:
        if not password:
            raise AuthError("empty password")  # an empty password is an anonymous bind in LDAP
        ldap3, server = self._server()
        uname = _ldap_escape(username)
        user_dn = None
        groups: list[str] = []
        if self.cfg.bind_dn:
            svc = self._connect(ldap3, server, self.cfg.bind_dn, os.environ.get(self.cfg.bind_password_env, ""))
            if self.cfg.start_tls:
                svc.start_tls()
            if not svc.bind():
                raise AuthError("LDAP service bind failed")
            svc.search(self.cfg.user_base_dn, self.cfg.user_filter.format(username=uname),
                       attributes=[self.cfg.group_attribute])
            if len(svc.entries) != 1:
                raise AuthError("user not found")
            entry = svc.entries[0]
            user_dn = entry.entry_dn
            groups = [str(x) for x in entry[self.cfg.group_attribute].values] if self.cfg.group_attribute in entry \
                else []
            svc.unbind()
        else:
            if not self.cfg.user_dn_template:
                raise AuthError("set auth.ldap.bind_dn or auth.ldap.user_dn_template")
            user_dn = self.cfg.user_dn_template.format(username=username)
        conn = self._connect(ldap3, server, user_dn, password)
        if self.cfg.start_tls:
            conn.start_tls()
        if not conn.bind():
            raise AuthError("invalid credentials")
        if not self.cfg.bind_dn:
            conn.search(self.cfg.user_base_dn, self.cfg.user_filter.format(username=uname),
                        attributes=[self.cfg.group_attribute])
            if conn.entries and self.cfg.group_attribute in conn.entries[0]:
                groups = [str(x) for x in conn.entries[0][self.cfg.group_attribute].values]
        conn.unbind()
        role = self.role_for(groups)
        if role is None:
            raise AuthError("user is in no group that maps to a role")
        return User(username=username, role=role, source="ldap")


class Authenticator:
    def __init__(self, cfg: AuthConfig, ldap: LDAPAuthenticator | None = None):
        self.cfg = cfg
        self.ldap = ldap or (LDAPAuthenticator(cfg.ldap) if cfg.ldap.enabled else None)
        secret = os.environ.get(cfg.session_secret_env)
        if cfg.enabled and not secret:
            log.warning("%s is not set: sessions use a random key and end when the pod restarts",
                        cfg.session_secret_env)
        self._key = (secret or secrets.token_hex(32)).encode()
        self._local = {u.username: u for u in cfg.users}

    def login(self, username: str, password: str) -> User:
        username = username.strip()
        local = self._local.get(username)
        if local is not None:
            if verify_password(password, local.password_hash):
                return User(username=username, role=local.role, source="local")
            raise AuthError("invalid credentials")
        if self.ldap is not None:
            return self.ldap.authenticate(username, password)
        raise AuthError("invalid credentials")

    # sessions ---------------------------------------------------------------------------------
    def issue(self, user: User) -> str:
        body = base64.urlsafe_b64encode(json.dumps({
            "u": user.username, "r": user.role, "s": user.source,
            "exp": int(time.time() + self.cfg.session_hours * 3600)}).encode()).decode()
        sig = hmac.new(self._key, body.encode(), hashlib.sha256).hexdigest()
        return f"{body}.{sig}"

    def read(self, token: str | None) -> User | None:
        if not token or "." not in token:
            return None
        body, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(sig, hmac.new(self._key, body.encode(), hashlib.sha256).hexdigest()):
            return None
        try:
            data = json.loads(base64.urlsafe_b64decode(body.encode()))
        except ValueError:
            return None
        if data.get("exp", 0) < time.time() or data.get("r") not in ROLES:
            return None
        return User(username=data["u"], role=data["r"], source=data.get("s", "local"))

    def webhook_ok(self, header: str | None) -> bool:
        if not self.cfg.webhook_token_env:
            return True
        expected = os.environ.get(self.cfg.webhook_token_env, "")
        given = (header or "").removeprefix("Bearer ").strip()
        return bool(expected) and hmac.compare_digest(given, expected)
