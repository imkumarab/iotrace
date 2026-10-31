"""Prometheus exposition of per-job Lustre counters.

Counters carry user/account/partition/job_name labels directly so the API can
answer "who" without joins. Values are the cumulative Lustre sums; Prometheus
rate()/increase() turn them into bytes/s, IOPS and ops/s.
"""

from __future__ import annotations

import threading
import time

from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.registry import Collector

from .lustre import JobCounters, slurm_job_id
from .slurm import JobInfo

LABELS = ["job_id", "user", "account", "partition", "job_name", "fs"]


class Snapshot:
    def __init__(self, jobs: dict[str, JobCounters], info: dict[str, JobInfo], fs: str, took_s: float):
        self.jobs, self.info, self.fs, self.took_s = jobs, info, fs, took_s
        self.time = time.time()


class JobStatsCollector(Collector):
    """Serves the latest snapshot that the poll loop stored via `update()`."""

    def __init__(self):
        self._lock = threading.Lock()
        self._snap: Snapshot | None = None
        self.errors = 0

    def update(self, snap: Snapshot) -> None:
        with self._lock:
            self._snap = snap

    def collect(self):
        with self._lock:
            snap = self._snap
        up = GaugeMetricFamily("iotrace_collector_up", "1 if the last jobstats poll succeeded")
        up.add_metric([], 1.0 if snap else 0.0)
        yield up
        err = CounterMetricFamily("iotrace_collector_errors", "Failed jobstats polls")
        err.add_metric([], self.errors)
        yield err
        if snap is None:
            return
        dur = GaugeMetricFamily("iotrace_collector_poll_seconds", "Time to read and parse jobstats")
        dur.add_metric([], snap.took_s)
        yield dur
        jobs_g = GaugeMetricFamily("iotrace_active_jobs", "Jobs present in jobstats")
        jobs_g.add_metric([], len(snap.jobs))
        yield jobs_g

        fams = {
            "rb": CounterMetricFamily("iotrace_job_read_bytes", "Bytes read by job", labels=LABELS),
            "wb": CounterMetricFamily("iotrace_job_write_bytes", "Bytes written by job", labels=LABELS),
            "ro": CounterMetricFamily("iotrace_job_read_ops", "Read RPCs by job", labels=LABELS),
            "wo": CounterMetricFamily("iotrace_job_write_ops", "Write RPCs by job", labels=LABELS),
            "md": CounterMetricFamily("iotrace_job_metadata_ops", "Metadata ops by job",
                                      labels=LABELS + ["op"]),
        }
        info_g = GaugeMetricFamily("iotrace_job_info", "Slurm job metadata",
                                   labels=LABELS + ["state"])
        for jid, c in snap.jobs.items():
            ji = snap.info.get(slurm_job_id(jid) or "", None) or JobInfo(jid, "unknown", "unknown", "unknown")
            lv = [jid, ji.user, ji.account, ji.partition, ji.job_name, snap.fs]
            fams["rb"].add_metric(lv, c.read_bytes)
            fams["wb"].add_metric(lv, c.write_bytes)
            fams["ro"].add_metric(lv, c.read_ops)
            fams["wo"].add_metric(lv, c.write_ops)
            for op, n in c.md_ops.items():
                fams["md"].add_metric(lv + [op], n)
            info_g.add_metric(lv + [ji.state], 1)
        yield from fams.values()
        yield info_g
