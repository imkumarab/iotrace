import os
import sys

import pytest
from ldap3 import MOCK_SYNC, OFFLINE_SLAPD_2_4, Connection, Server

from iotrace.auth import (Authenticator, LDAPAuth, LoginLimiter, Sessions, User, UserStore,
                          hash_password, verify_password)
from iotrace.config import Settings

FAST = 1000  # PBKDF2 iterations in tests; production uses 600k


def test_password_hash_roundtrip():
    h = hash_password("correct horse", FAST)
    assert h.startswith("pbkdf2_sha256$1000$")
    assert verify_password("correct horse", h)
    assert not verify_password("correct hors", h)
    assert not verify_password("x", "garbage") and not verify_password("x", "md5$1$a$b")
    assert hash_password("same", FAST) != hash_password("same", FAST)   # salted


def test_user_store(tmp_path):
    store = UserStore(tmp_path / "users.json")
    store.set("alice", "s3cret-pass", "admin", iterations=FAST)
    assert store.get("alice")["role"] == "admin" and "s3cret" not in (tmp_path / "users.json").read_text()
    with pytest.raises(ValueError):
        store.set("bad name", "s3cret-pass", iterations=FAST)
    with pytest.raises(ValueError):
        store.set("bob", "short", iterations=FAST)
    with pytest.raises(ValueError):
        store.set("carol")            # new user needs a password
    if sys.platform != "win32":
        assert oct(os.stat(tmp_path / "users.json").st_mode & 0o777) == "0o640"
    assert store.delete("alice") and not store.delete("alice")


def test_sessions_sign_and_expire():
    s = Sessions(b"k" * 32, hours=1)
    tok = s.issue(User("alice", "admin", "local", "fp"), now=1000)
    assert s.read(tok, now=1001)["u"] == "alice"
    assert s.read(tok, now=1000 + 3601) is None                       # expired
    body, sig = tok.split(".")
    forged = body.replace(body[5], "A" if body[5] != "A" else "B") + "." + sig
    assert s.read(forged, now=1001) is None                           # tampered
    assert Sessions(b"x" * 32).read(tok, now=1001) is None            # other key
    assert s.read(None) is None and s.read("nonsense") is None


def test_limiter_locks_and_unlocks():
    lim = LoginLimiter(max_failures=3, window_s=60)
    keys = ["ip:1.2.3.4", "user:alice"]
    for i in range(3):
        assert lim.locked_for(keys, now=100 + i) == 0
        lim.failed(keys, now=100 + i)
    assert lim.locked_for(keys, now=105) > 0
    assert lim.locked_for(["user:alice"], now=161) == 0                # window passed
    lim.failed(["user:bob"], now=200)
    lim.succeeded("user:bob")
    assert lim.locked_for(["user:bob"], now=201) == 0


def local_auth(tmp_path, **kw):
    s = Settings(auth="local", users_file=str(tmp_path / "users.json"), secret_key="k" * 32, **kw)
    a = Authenticator(s)
    a.store.set("alice", "alice-pass-1", "admin", iterations=FAST)
    a.store.set("bob", "bob-pass-12", "user", iterations=FAST)
    return a


def test_local_login_and_revocation(tmp_path):
    a = local_auth(tmp_path)
    assert a.login("alice", "wrong") is None and a.login("nobody", "x" * 10) is None
    assert a.login("bob", "") is None and a.login("../etc", "x" * 10) is None
    bob = a.login("bob", "bob-pass-12")
    assert bob.role == "user"
    tok = a.sessions.issue(bob)
    assert a.validate(tok).name == "bob"
    a.store.set("bob", role="admin")                     # role change applies at once
    assert a.validate(tok).role == "admin"
    a.store.set("bob", "new-pass-123", iterations=FAST)   # password change ends sessions
    assert a.validate(tok) is None
    tok = a.sessions.issue(a.login("bob", "new-pass-123"))
    a.store.delete("bob")                                 # deletion ends sessions
    assert a.validate(tok) is None


def ldap_connect(dn, pw):
    c = Connection(Server("fake", get_info=OFFLINE_SLAPD_2_4), user=dn, password=pw, client_strategy=MOCK_SYNC)
    c.strategy.add_entry("uid=carol,ou=People,dc=hpc,dc=com",
                         {"uid": "carol", "userPassword": "carol-pass-1", "objectClass": "posixAccount"})
    c.strategy.add_entry("uid=dave,ou=People,dc=hpc,dc=com",
                         {"uid": "dave", "userPassword": "dave-pass-1", "objectClass": "posixAccount"})
    c.strategy.add_entry("cn=hpcadmins,ou=Group,dc=hpc,dc=com",
                         {"cn": "hpcadmins", "objectClass": "posixGroup", "memberUid": ["dave"]})
    return c


def test_ldap_login_roles_and_safety(tmp_path):
    s = Settings(auth="ldap", users_file=str(tmp_path / "users.json"), secret_key="k" * 32,
                 ldap_user_dn="uid={username},ou=People,dc=hpc,dc=com",
                 ldap_admin_group="cn=hpcadmins,ou=Group,dc=hpc,dc=com")
    a = Authenticator(s, ldap=LDAPAuth(s, ldap_connect))
    carol = a.login("carol", "carol-pass-1")
    assert carol == User("carol", "user", "ldap")
    assert a.login("dave", "dave-pass-1").role == "admin"       # via the admin group
    assert a.login("carol", "nope") is None
    assert a.login("carol", "") is None                         # no anonymous bind
    assert a.login("*)(uid=*", "x") is None                     # rejected before LDAP
    assert a.validate(a.sessions.issue(carol)).name == "carol"
    s.admin_users = "carol"                                     # admin_users also grants admin
    assert a.validate(a.sessions.issue(carol)).role == "admin"
    # A local account with the same name takes precedence over LDAP.
    a.store.set("carol", "local-pass-1", "user", iterations=FAST)
    assert a.login("carol", "carol-pass-1") is None and a.login("carol", "local-pass-1").source == "local"
