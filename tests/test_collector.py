from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.parser import text_string_to_metric_families

from iotrace.collector.__main__ import poll_once
from iotrace.collector.metrics import JobStatsCollector
from iotrace.collector.simulate import Simulator
from iotrace.collector.slurm import parse_pipe_table


def scrape(collector) -> dict:
    reg = CollectorRegistry()
    reg.register(collector)
    out = {}
    for fam in text_string_to_metric_families(generate_latest(reg).decode()):
        for s in fam.samples:
            out.setdefault(s.name, []).append(s)
    return out


def test_simulator_round_trips_through_parser_and_exporter():
    sim = Simulator(n_jobs=12, seed=1)
    sim.last -= 60  # pretend a minute passed so counters move
    col = JobStatsCollector()

    def resolver(ids):
        known = sim.job_info()
        return {i: known[i] for i in ids if i in known}

    snap = poll_once(lambda: (sim.step(), sim.lctl_text())[1], resolver, col, "scratch")
    assert len(snap.jobs) == 12
    m = scrape(col)
    assert m["iotrace_collector_up"][0].value == 1
    users = {s.labels["user"] for s in m["iotrace_job_write_bytes_total"]}
    assert users and "unknown" not in users
    assert sum(s.value for s in m["iotrace_job_write_bytes_total"]) > 0
    ops = {s.labels["op"] for s in m["iotrace_job_metadata_ops_total"]}
    assert "stat" in ops and "getattr" not in ops


def test_counters_are_monotonic_in_simulation():
    sim = Simulator(n_jobs=5, seed=2)
    from iotrace.collector.lustre import parse_job_stats
    sim.last -= 30
    sim.step()
    a = parse_job_stats(sim.lctl_text())
    sim.last -= 30
    sim.step()
    b = parse_job_stats(sim.lctl_text())
    for jid in set(a) & set(b):
        assert b[jid].write_bytes >= a[jid].write_bytes
        assert b[jid].read_ops >= a[jid].read_ops


def test_collector_down_before_first_poll():
    m = scrape(JobStatsCollector())
    assert m["iotrace_collector_up"][0].value == 0
    assert "iotrace_job_read_bytes_total" not in m


def test_parse_squeue_and_sacct_lines():
    t = parse_pipe_table("4211873|alice|physics|compute|lammps|RUNNING\n"
                         "4211874.batch|bob|cse|gpu|train|CANCELLED by 1001\n\nbad|line\n")
    assert t["4211873"].user == "alice" and t["4211873"].partition == "compute"
    assert t["4211874"].state == "CANCELLED"
