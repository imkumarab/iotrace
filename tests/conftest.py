import time

import pytest
from prometheus_client import CollectorRegistry, generate_latest

from iotrace.api.sources import DirectSource
from iotrace.collector.__main__ import poll_once
from iotrace.collector.metrics import JobStatsCollector
from iotrace.collector.simulate import Simulator


@pytest.fixture()
def sim_source(monkeypatch):
    """A DirectSource holding the last 10 minutes of a simulated 30-job cluster.

    The clock is pinned to "now" for the rest of the test, so rates are stable.
    """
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

    for _ in range(61):
        poll_once(lambda: (sim.step(), sim.lctl_text())[1], resolver, col, "scratch")
        src.ingest(generate_latest(reg).decode(), now=clock[0])
        clock[0] += 10
    clock[0] -= 10
    return src
