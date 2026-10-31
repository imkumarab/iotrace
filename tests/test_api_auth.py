"""Login, roles and per-user scoping through the HTTP API."""

import pytest
from fastapi.testclient import TestClient

from iotrace.api.main import COOKIE, create_app
from iotrace.auth import Authenticator
from iotrace.config import Settings

H = {"X-IOTrace": "1"}


@pytest.fixture()
def setup(sim_source, tmp_path):
    s = Settings(auth="local", users_file=str(tmp_path / "users.json"), secret_key="k" * 32,
                 state_dir=str(tmp_path))
    auth = Authenticator(s)
    auth.store.set("root-admin", "admin-pass-1", "admin", iterations=1000)
    # A regular account named after one of the simulated job owners.
    owner = sim_source.job_rates()[0].user
    auth.store.set(owner, "owner-pass-1", "user", iterations=1000)
    app = create_app(s, source=sim_source, notify_loop=False, authenticator=auth)
    with TestClient(app) as c:
        yield c, owner, app


def login(c, user, pw):
    return c.post("/auth/login", json={"username": user, "password": pw}, headers=H)


def test_everything_needs_login(setup):
    c, _, _ = setup
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert c.get("/login").status_code == 200
    for path in ("/top-jobs", "/alerts", "/timeline", "/report/weekly", "/job/1", "/auth/me"):
        assert c.get(path).status_code == 401, path
    assert c.get("/health").json().keys() == {"status"}       # no details anonymously
    assert c.get("/docs").status_code == 404                   # API docs off with auth


def test_login_flow_and_csrf(setup):
    c, _, _ = setup
    assert c.post("/auth/login", json={"username": "root-admin", "password": "admin-pass-1"}).status_code == 403
    r = c.post("/auth/login", json={"username": "root-admin", "password": "admin-pass-1"},
               headers={**H, "Origin": "http://evil.example"})
    assert r.status_code == 403
    assert login(c, "root-admin", "wrong-pass").status_code == 401
    r = login(c, "root-admin", "admin-pass-1")
    assert r.status_code == 200 and r.json()["user"]["role"] == "admin"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert c.get("/auth/me").json()["sees_all"] is True
    assert c.get("/", follow_redirects=False).status_code == 200
    assert c.get("/login", follow_redirects=False).status_code == 303
    assert "collector_up" in c.get("/health").json()
    c.post("/auth/logout", headers=H)
    c.cookies.clear()
    assert c.get("/top-jobs").status_code == 401


def test_lockout_after_repeated_failures(setup):
    c, _, _ = setup
    for _ in range(5):
        assert login(c, "root-admin", "bad-password").status_code == 401
    r = login(c, "root-admin", "admin-pass-1")                  # right password, still locked
    assert r.status_code == 429 and "Retry-After" in r.headers


def test_regular_user_sees_only_own_jobs(setup):
    c, owner, _ = setup
    assert login(c, owner, "owner-pass-1").status_code == 200
    me = c.get("/auth/me").json()
    assert me["user"]["role"] == "user" and me["sees_all"] is False
    top = c.get("/top-jobs?limit=500").json()
    assert top["scope"] == "own" and top["jobs"]
    assert {j["user"] for j in top["jobs"]} == {owner}
    assert all(a["user"] == owner for a in c.get("/alerts").json()["alerts"])
    rep = c.get("/report/weekly").json()
    assert [r["user"] for r in rep["by_user"]] == [owner]
    assert c.get("/alerts").json()["recently_notified"] == []


def test_user_cannot_open_someone_elses_job(setup):
    c, owner, _ = setup
    login(c, "root-admin", "admin-pass-1")
    other = next(j["job_id"] for j in c.get("/top-jobs?limit=500").json()["jobs"] if j["user"] != owner)
    assert c.get(f"/job/{other}").status_code == 200
    c.cookies.clear()
    login(c, owner, "owner-pass-1")
    assert c.get(f"/job/{other}").status_code == 404


def test_acknowledge_is_admin_only_and_persists(setup, tmp_path):
    c, owner, app = setup
    login(c, owner, "owner-pass-1")
    assert c.post("/alerts/ack", json={"job_id": "1", "rule": "x"}, headers=H).status_code == 403
    c.cookies.clear()
    login(c, "root-admin", "admin-pass-1")
    before = c.get("/alerts").json()
    a = before["alerts"][0]
    assert c.post("/alerts/ack", json={"job_id": a["job_id"], "rule": a["rule"]}).status_code == 403  # no header
    r = c.post("/alerts/ack", json={"job_id": a["job_id"], "rule": a["rule"], "hours": 4, "note": "called user"}, headers=H)
    assert r.status_code == 200
    after = c.get("/alerts").json()
    assert after["count"] == before["count"] - 1
    acked = [x for x in after["acknowledged"] if x["job_id"] == a["job_id"] and x["rule"] == a["rule"]]
    assert acked and acked[0]["acknowledged"]["by"] == "root-admin"
    assert (tmp_path / "acks.json").exists()
    flags = next(j for j in c.get("/top-jobs?limit=500").json()["jobs"] if j["job_id"] == a["job_id"])["flags"]
    assert any(f["acknowledged"] for f in flags if f["rule"] == a["rule"])
    assert c.post("/alerts/unack", json={"job_id": a["job_id"], "rule": a["rule"]}, headers=H).json()["ok"]
    assert c.get("/alerts").json()["count"] == before["count"]
