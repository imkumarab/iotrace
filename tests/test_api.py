"""API tests run against a DirectSource fed by the simulator, so no network is needed."""

import time

import pytest
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry, generate_latest

from iotrace.api.main import create_app
from iotrace.api.sources import DirectSource
from iotrace.collector.__main__ import poll_once
from iotrace.collector.metrics import JobStatsCollector
from iotrace.collector.simulate import Simulator
from iotrace.config import Settings


@pytest.fixture()
def client(monkeypatch):
    real_now = time.time()
    clock = [real_now - 600]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    sim = Simulator(n_jobs=30, seed=7)
    col = JobStatsCollector()
    reg = CollectorRegistry()
    reg.register(col)
    src = DirectSource("unused", window_s=60, start=False)

    def resolver(ids):
        known = sim.job_info()
        return {i: known[i] for i in ids if i in known}

    # Feed the last 10 minutes of scrapes, 10 s apart, ending at the real "now".
    for _ in range(61):
        poll_once(lambda: (sim.step(), sim.lctl_text())[1], resolver, col, "scratch")
        src.ingest(generate_latest(reg).decode(), now=clock[0])
        clock[0] += 10
    clock[0] -= 10

    app = create_app(Settings(), source=src, notify_loop=False)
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


def test_dashboard_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "IOTrace" in r.text
