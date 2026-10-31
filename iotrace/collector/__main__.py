"""iotrace-collector: poll Lustre jobstats, map to Slurm jobs, serve Prometheus metrics.

    iotrace-collector --simulate                 # fake cluster, no Lustre/Slurm needed
    iotrace-collector --fs scratch --port 9105   # on an MDS/OSS (read-only lctl)
"""

from __future__ import annotations

import argparse
import logging
import time

from prometheus_client import REGISTRY, start_http_server

from .lustre import LctlReader, parse_job_stats, slurm_job_id
from .metrics import JobStatsCollector, Snapshot
from .simulate import Simulator
from .slurm import SlurmResolver

log = logging.getLogger("iotrace.collector")


def poll_once(source, resolver, collector: JobStatsCollector, fs: str) -> Snapshot:
    t0 = time.perf_counter()
    jobs = parse_job_stats(source())
    ids = sorted({sid for j in jobs if (sid := slurm_job_id(j))})
    info = resolver(ids)
    snap = Snapshot(jobs, info, fs, time.perf_counter() - t0)
    collector.update(snap)
    return snap


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="iotrace-collector", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--simulate", action="store_true", help="generate realistic fake data")
    ap.add_argument("--jobs", type=int, default=25, help="simulated concurrent jobs")
    ap.add_argument("--seed", type=int, default=None, help="simulator random seed")
    ap.add_argument("--fs", default="scratch", help="file system name label")
    ap.add_argument("--host", default="0.0.0.0", help="metrics listen address")
    ap.add_argument("--port", type=int, default=9105, help="metrics listen port")
    ap.add_argument("--interval", type=float, default=10.0, help="poll interval seconds")
    ap.add_argument("--lctl", default="lctl", help="path to lctl")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    collector = JobStatsCollector()
    REGISTRY.register(collector)

    if a.simulate:
        sim = Simulator(n_jobs=a.jobs, seed=a.seed)

        def source():
            sim.step()
            return sim.lctl_text()

        def resolver(ids):
            known = sim.job_info()
            return {i: known[i] for i in ids if i in known}
        log.info("simulate mode: %d concurrent jobs", a.jobs)
    else:
        source = LctlReader(a.lctl).read
        resolver = SlurmResolver().resolve

    start_http_server(a.port, addr=a.host)
    log.info("serving metrics on http://%s:%d/metrics every %.0fs", a.host, a.port, a.interval)
    while True:
        try:
            snap = poll_once(source, resolver, collector, a.fs)
            log.debug("polled %d jobs in %.3fs", len(snap.jobs), snap.took_s)
        except Exception:  # keep serving the last good snapshot
            collector.errors += 1
            log.exception("jobstats poll failed")
        time.sleep(a.interval)


if __name__ == "__main__":
    main()
