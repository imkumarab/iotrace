"""API data tests (login disabled) against a DirectSource fed by the simulator."""

import pytest
from fastapi.testclient import TestClient

from iotrace.api.main import create_app
from iotrace.config import Settings


@pytest.fixture()
def client(sim_source):
    app = create_app(Settings(auth="none"), source=sim_source, notify_loop=False)
    with TestClient(app) as c:
        yield c


def test_top_jobs(client):
    r = client.get("/top-jobs?limit=10")
    assert r.status_code == 200
    body = r.json()
    assert body["summary"]["jobs"] >= 25
    jobs = body["jobs"]
    assert len(jobs) == 10
    assert jobs[0]["impact"] >= jobs[-1]["impact"]
    assert jobs[0]["user"] != "unknown"
    by_bw = client.get("/top-jobs?sort=bandwidth").json()["jobs"]
    assert by_bw[0]["bandwidth_Bps"] >= by_bw[1]["bandwidth_Bps"]
    assert client.get("/top-jobs?sort=nope").status_code == 400


def test_alerts_have_explanations(client):
    body = client.get("/alerts").json()
    assert body["count"] > 0
    rules = {a["rule"] for a in body["alerts"]}
    assert rules & {"small_file_storm", "metadata_flood", "low_avg_io_size", "bandwidth_hog"}
    for a in body["alerts"]:
        assert a["explanation"] and a["suggestion"]


def test_job_detail_and_404(client):
    jid = client.get("/top-jobs?limit=1").json()["jobs"][0]["job_id"]
    body = client.get(f"/job/{jid}?range_s=600&step_s=30").json()
    assert body["active"] and body["current"]["job_id"] == jid
    assert 18 <= len(body["history"]["write_Bps"]) <= 21   # 10 min of history at 30 s steps
    assert any(v > 0 for _, v in body["history"]["write_Bps"] + body["history"]["read_Bps"])
    assert client.get("/job/does-not-exist").status_code == 404


def test_weekly_report(client):
    body = client.get("/report/weekly").json()
    assert body["by_user"] and body["by_account"]
    assert body["note"]  # only ~10 min of history in the test
    first = body["by_user"][0]
    assert first["read_bytes"] + first["write_bytes"] > 0


def test_timeline_sums_all_jobs(client):
    body = client.get("/timeline?range_s=600").json()
    s = body["series"]
    assert set(s) == {"read_Bps", "write_Bps", "read_iops", "write_iops", "md_ops"}
    last_write = s["write_Bps"][-1][1]
    total_now = client.get("/top-jobs?limit=1").json()["summary"]["write_Bps"]
    assert last_write > 0 and abs(last_write - total_now) / total_now < 0.25


def test_dashboard_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "IOTrace" in r.text
    assert client.get("/static/app.js").status_code == 200
    assert "script-src 'self'" in r.headers["content-security-policy"]
