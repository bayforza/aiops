"""Login: local users with scrypt hashes, LDAP / Active Directory groups to roles, signed sessions."""

from __future__ import annotations

from fastapi.testclient import TestClient

from aiops_copilot.auth import COOKIE, Authenticator, AuthError, LDAPAuthenticator, User, hash_password, verify_password
from aiops_copilot.config import AuthConfig, LDAPConfig, LocalUser
from aiops_copilot.pipeline import Pipeline
from aiops_copilot.server import create_app
from aiops_copilot.store import Store


def test_password_hash_roundtrip():
    h = hash_password("correct horse battery")
    assert h.startswith("scrypt$") and "correct" not in h
    assert verify_password("correct horse battery", h)
    assert not verify_password("wrong", h) and not verify_password("x", "garbage")


def make_client(settings, runbooks, monkeypatch, ldap=None):
    monkeypatch.setenv("AIOPS_SESSION_SECRET", "test-secret")
    monkeypatch.setenv("AM_TOKEN", "hook-token")
    settings.auth = AuthConfig(enabled=True, secure_cookies=False, webhook_token_env="AM_TOKEN", users=[
        LocalUser(username="ops", password_hash=hash_password("operator-pass-1"), role="operator"),
        LocalUser(username="audit", password_hash=hash_password("viewer-pass-12"), role="viewer")])
    auth = Authenticator(settings.auth, ldap=ldap)
    return TestClient(create_app(Pipeline(settings, [], runbooks), store=Store(":memory:"), auth=auth))


def test_api_and_ui_need_a_login(settings, runbooks, monkeypatch):
    c = make_client(settings, runbooks, monkeypatch)
    assert c.get("/api/incidents").status_code == 401
    r = c.get("/ui/", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/ui/login.html"
    assert c.get("/healthz").status_code == 200
    assert c.post("/api/login", json={"username": "ops", "password": "nope"}).status_code == 401
    r = c.post("/api/login", json={"username": "ops", "password": "operator-pass-1"})
    assert r.status_code == 200 and r.json()["role"] == "operator"
    assert c.get("/api/incidents").status_code == 200
    assert c.get("/api/me").json()["username"] == "ops"


def test_viewer_cannot_change_anything(settings, runbooks, monkeypatch):
    c = make_client(settings, runbooks, monkeypatch)
    c.post("/api/login", json={"username": "audit", "password": "viewer-pass-12"})
    assert c.get("/api/stats").status_code == 200
    assert c.post("/api/incidents/x/status", json={"status": "resolved"}).status_code == 403


def test_tampered_or_expired_session_is_rejected(settings, runbooks, monkeypatch):
    monkeypatch.setenv("AIOPS_SESSION_SECRET", "s")
    a = Authenticator(AuthConfig(enabled=True, session_hours=-1))
    assert a.read(a.issue(User("ops", "admin", "local"))) is None
    b = Authenticator(AuthConfig(enabled=True))
    token = b.issue(User("ops", "viewer", "local"))
    body, sig = token.rsplit(".", 1)
    assert b.read(token).role == "viewer"
    assert b.read(body.replace("v", "w", 1) + "." + sig) is None


def test_webhook_needs_the_alertmanager_token(settings, runbooks, monkeypatch):
    c = make_client(settings, runbooks, monkeypatch)
    assert c.post("/webhook/alertmanager", json={"alerts": []}).status_code == 401
    r = c.post("/webhook/alertmanager", json={"alerts": []}, headers={"Authorization": "Bearer hook-token"})
    assert r.status_code == 202


class FakeLDAP(LDAPAuthenticator):
    def authenticate(self, username, password):
        if (username, password) != ("bayram", "ad-pass"):
            raise AuthError("invalid credentials")
        role = self.role_for(["CN=AIOps-Admins,OU=Groups,DC=corp,DC=local", "CN=Domain Users,DC=corp,DC=local"])
        return User(username, role, "ldap")


def test_ldap_groups_map_to_roles(settings, runbooks, monkeypatch):
    ldap = FakeLDAP(LDAPConfig(enabled=True, group_roles={"AIOps-Admins": "admin", "AIOps-Viewers": "viewer"}))
    c = make_client(settings, runbooks, monkeypatch, ldap=ldap)
    r = c.post("/api/login", json={"username": "bayram", "password": "ad-pass"})
    assert r.json() == {"username": "bayram", "role": "admin", "auth": True}
    assert COOKIE in c.cookies


def test_ldap_role_mapping_and_escaping():
    ldap = LDAPAuthenticator(LDAPConfig(group_roles={"CN=Ops,DC=x": "operator", "viewers": "viewer"}))
    assert ldap.role_for(["cn=ops,dc=x"]) == "operator"
    assert ldap.role_for(["CN=Viewers,OU=G,DC=x"]) == "viewer"
    assert ldap.role_for(["CN=Other,DC=x"]) is None
    from aiops_copilot.auth import _ldap_escape
    assert _ldap_escape("a*)(uid=*") == "a\\2a\\29\\28uid=\\2a"
    try:
        ldap.authenticate("x", "")
    except AuthError as exc:
        assert "empty password" in str(exc)


def test_ldap_flow_against_an_offline_directory(monkeypatch):
    """The real bind/search/bind sequence, against ldap3's in-memory mock directory."""
    import ldap3

    monkeypatch.setenv("AIOPS_LDAP_BIND_PASSWORD", "svc-pass")
    entries = {
        "CN=svc-aiops,OU=Svc,DC=corp,DC=local": {"objectClass": ["user"], "sAMAccountName": "svc-aiops",
                                                  "userPassword": "svc-pass"},
        "CN=Bayram,OU=Users,DC=corp,DC=local": {"objectClass": ["user"], "sAMAccountName": "bayram",
                                                 "userPassword": "ad-pass",
                                                 "memberOf": ["CN=AIOps-Operators,OU=Groups,DC=corp,DC=local"]},
    }

    class Offline(LDAPAuthenticator):
        def _server(self):
            return ldap3, ldap3.Server("fake-dc")

        def _connect(self, ldap3_mod, server, dn, password):
            conn = ldap3_mod.Connection(server, dn, password, client_strategy=ldap3_mod.MOCK_SYNC)
            for edn, attrs in entries.items():
                conn.strategy.add_entry(edn, attrs)
            return conn

    cfg = LDAPConfig(enabled=True, bind_dn="CN=svc-aiops,OU=Svc,DC=corp,DC=local", user_base_dn="DC=corp,DC=local",
                     group_roles={"AIOps-Operators": "operator"})
    user = Offline(cfg).authenticate("bayram", "ad-pass")
    assert (user.username, user.role, user.source) == ("bayram", "operator", "ldap")
    for bad in (("bayram", "wrong"), ("nobody", "x"), ("*", "ad-pass")):
        try:
            Offline(cfg).authenticate(*bad)
            raise AssertionError(f"{bad} should fail")
        except AuthError:
            pass


def test_login_page_assets_are_open(settings, runbooks, monkeypatch):
    # The login page loads its translations before anyone is signed in.
    c = make_client(settings, runbooks, monkeypatch)
    for path in ("/ui/login.html", "/ui/login.js", "/ui/i18n.js", "/ui/app.css"):
        assert c.get(path, follow_redirects=False).status_code == 200, path
    assert c.get("/ui/app.js", follow_redirects=False).status_code in (302, 307)
