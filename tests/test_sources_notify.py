from iotrace.api.sources import DirectSource, PrometheusSource, SlurmEnrichedSource, normalize_url
from iotrace.collector.slurm import JobInfo
from iotrace.config import Thresholds
from iotrace.rules import bandwidth_hog
from iotrace.config import Settings, load_settings
from iotrace.notify import Notifier, owner_email_text
from iotrace.rules import Finding


def metrics(v: float) -> str:
    return ("# TYPE iotrace_job_write_bytes counter\n"
            f'iotrace_job_write_bytes_total{{job_id="9",user="u",account="a",partition="p",job_name="n",fs="s"}} {v}\n')


def test_direct_rate_handles_counter_reset():
    src = DirectSource("unused", window_s=60, scrape_s=10, start=False)
    src.ingest(metrics(0), now=100)
    src.ingest(metrics(1000), now=110)
    src.ingest(metrics(300), now=120)   # Lustre cleared the job's stats and it restarted
    (j,) = src.job_rates(now=120)
    assert j.write_Bps == (1000 + 300) / 20


def test_direct_sustained_needs_full_window():
    src = DirectSource("unused", window_s=60, scrape_s=10, start=False)
    for i in range(7):                       # one minute of history only
        src.ingest(metrics(i * 1e10), now=100 + i * 10)
    (j,) = src.job_rates(sustain_s=300, now=160)
    assert j.write_Bps > 0 and j.sustained_Bps == 0.0
    for i in range(7, 32):                   # now five minutes
        src.ingest(metrics(i * 1e10), now=100 + i * 10)
    (j,) = src.job_rates(sustain_s=300, now=410)
    assert j.sustained_Bps == j.write_Bps


def test_direct_sums_same_job_across_collectors():
    # The same job shows up on an MDS and two OSS collectors with identical labels.
    src = DirectSource("mds:9105,oss1:9105,oss2:9105", window_s=60, scrape_s=10, start=False)
    for inst, scale in (("mds", 0), ("oss1", 1000), ("oss2", 3000)):
        src.ingest(metrics(0), now=100, instance=inst)
        src.ingest(metrics(scale * 10), now=110, instance=inst)
    (j,) = src.job_rates(now=110)
    assert j.write_Bps == 4000
    assert src.urls == ["http://mds:9105/metrics", "http://oss1:9105/metrics",
                        "http://oss2:9105/metrics"]


def test_normalize_url():
    assert normalize_url("oss1:9105") == "http://oss1:9105/metrics"
    assert normalize_url("https://x:1/custom") == "https://x:1/custom"


def test_slurm_enrichment_fills_unknown_owner():
    text = ("# TYPE iotrace_job_write_bytes counter\n"
            'iotrace_job_write_bytes_total{job_id="77",user="unknown",account="unknown",'
            'partition="unknown",job_name="",fs="s"} %s\n')
    src = DirectSource("unused", window_s=60, scrape_s=10, start=False)
    src.ingest(text % 0, now=100)
    src.ingest(text % 100, now=110)
    calls = []

    def resolver(ids):
        calls.append(ids)
        return {"77": JobInfo("77", "carol", "chem", "gpu", "md_run", "RUNNING")}

    wrapped = SlurmEnrichedSource(src, resolver)
    (j,) = wrapped.job_rates(now=110)
    assert (j.user, j.account, j.partition, j.job_name) == ("carol", "chem", "gpu", "md_run")
    rows, _ = wrapped.totals(3600, now=110)
    assert rows[0]["user"] == "carol" and calls == [["77"], ["77"]]
    assert wrapped.health()["source"] == "direct"   # everything else passes through


class FakePrometheus(PrometheusSource):
    """Answers PromQL by metric name; the 'offset' (seen 5 min ago) query returns nothing."""

    def __init__(self):
        super().__init__("http://prom", 60)
        self.queries = []

    def _query(self, q):
        self.queries.append(q)
        lab = {"job_id": "5", "user": "u", "account": "a", "partition": "p", "job_name": "n"}
        if "offset" in q or "metadata" in q:
            return []
        return [{"metric": lab, "value": [0, str(3 * 2**30)]}]


def test_prometheus_new_job_is_not_a_sustained_hog():
    src = FakePrometheus()
    (j,) = src.job_rates(sustain_s=300)
    assert j.bandwidth >= 2 * 2**30 and j.sustained_Bps == 0.0
    assert bandwidth_hog(j, Thresholds()) is None
    # read and write are queried separately (one selector for both is rejected by Prometheus)
    assert not any("__name__" in q for q in src.queries)


def test_direct_drops_stale_jobs():
    src = DirectSource("unused", window_s=60, scrape_s=10, start=False)
    src.ingest(metrics(0), now=100)
    src.ingest(metrics(10), now=110)
    assert src.job_rates(now=115)
    assert src.job_rates(now=1000) == []


def finding(job="1", rule="metadata_flood"):
    return Finding(rule, "Metadata flood", "warning", job, "alice", "physics", "x", "y", 3000, 2000)


def test_notifier_dedupes():
    n = Notifier(Settings(), renotify_s=3600)
    assert len(n.handle([finding()], now=0)) == 1
    assert n.handle([finding()], now=100) == []
    assert len(n.handle([finding()], now=4000)) == 1
    assert len(n.handle([finding(job="2")], now=4001)) == 1


def test_owner_email_is_friendly():
    subject, body = owner_email_text(finding())
    assert "1" in subject and body.startswith("Hi alice")


def test_settings_env_override(monkeypatch, tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("notify_channel: webhook\nthresholds:\n  metadata_ops_rate: 500\n")
    monkeypatch.setenv("IOTRACE_RATE_WINDOW_S", "120")
    monkeypatch.setenv("IOTRACE_NOTIFY_OWNERS", "true")
    s = load_settings(str(cfg))
    assert s.notify_channel == "webhook" and s.rate_window_s == 120 and s.notify_owners is True
    assert s.thresholds.metadata_ops_rate == 500.0
