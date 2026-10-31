"""Simulated Lustre + Slurm, so the whole stack runs on a laptop.

The simulator renders real `lctl get_param` text, so simulate mode exercises the
same parser and code path as a live cluster.
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass, field

from .lustre import JobCounters
from .slurm import JobInfo

KiB, MiB, GiB = 1024, 1024**2, 1024**3

# Each profile: per-second rates (mean) for one job. Values are deliberately in the
# range real Lustre jobs show so the detection thresholds behave as they would live.
PROFILES = {
    # Large sequential checkpoints: high bandwidth, big I/O, few files.
    "checkpoint": dict(read_Bps=50 * MiB, write_Bps=900 * MiB, io_size=4 * MiB,
                       md={"open": 2, "close": 2, "stat": 5}),
    # Thousands of tiny output files per second.
    "small_file_storm": dict(read_Bps=2 * MiB, write_Bps=20 * MiB, io_size=8 * KiB,
                             md={"open": 900, "close": 900, "mknod": 400, "stat": 600, "unlink": 50}),
    # A script stat()ing/polling the same tree in a loop, or Python imports from Lustre.
    "metadata_flood": dict(read_Bps=1 * MiB, write_Bps=0.2 * MiB, io_size=32 * KiB,
                           md={"stat": 6000, "open": 120, "close": 120, "getxattr": 300}),
    # Unbuffered tiny reads/writes, e.g. fprintf per value or 4 KiB random reads.
    "small_io": dict(read_Bps=24 * MiB, write_Bps=8 * MiB, io_size=4 * KiB,
                     md={"open": 4, "close": 4, "stat": 20}),
    # Many-node job streaming data flat out.
    "bandwidth_hog": dict(read_Bps=3.5 * GiB, write_Bps=0.6 * GiB, io_size=8 * MiB,
                          md={"open": 20, "close": 20, "stat": 60}),
    # Ordinary well-behaved jobs: the bulk of the queue.
    "normal": dict(read_Bps=30 * MiB, write_Bps=15 * MiB, io_size=1 * MiB,
                   md={"open": 5, "close": 5, "stat": 25}),
    "quiet": dict(read_Bps=1 * MiB, write_Bps=0.5 * MiB, io_size=512 * KiB,
                  md={"open": 1, "close": 1, "stat": 3}),
}
PROFILE_WEIGHTS = {"normal": 40, "quiet": 25, "checkpoint": 10, "small_io": 7,
                   "small_file_storm": 6, "metadata_flood": 6, "bandwidth_hog": 6}

USERS = [("asharma", "physics"), ("rkumar", "cse"), ("pmehta", "bio"), ("lgupta", "chem"),
         ("vsingh", "cse"), ("nrao", "climate"), ("dpatel", "physics"), ("kiyer", "bio"),
         ("mjain", "materials"), ("sverma", "climate"), ("tbose", "aero"), ("hreddy", "cse")]
JOB_NAMES = {"checkpoint": ["lammps_md", "gromacs_run", "wrf_forecast"],
             "small_file_storm": ["preprocess_imgs", "split_fastq", "dump_frames"],
             "metadata_flood": ["py_sweep", "find_results", "watch_outputs"],
             "small_io": ["csv_logger", "blast_search", "random_read_bench"],
             "bandwidth_hog": ["ior_stream", "reanalysis_read", "train_imagenet"],
             "normal": ["vasp_relax", "cp2k_opt", "openfoam_case", "matlab_batch"],
             "quiet": ["r_analysis", "post_plot", "jupyter_batch"]}
PARTITIONS = ["compute", "gpu", "highmem", "debug"]
FS = "scratch"
N_OSTS = 8


@dataclass
class SimJob:
    info: JobInfo
    profile: str
    start: float
    duration: float
    osts: list[int]
    phase: float = field(default_factory=lambda: random.random() * 6.28)
    counters: JobCounters | None = None


class Simulator:
    """Keeps a rolling population of jobs and advances their cumulative counters."""

    def __init__(self, n_jobs: int = 25, seed: int | None = None, time_scale: float = 1.0):
        self.rng = random.Random(seed)
        self.n_jobs = n_jobs
        self.time_scale = time_scale
        self.next_id = 4_210_000 + self.rng.randint(0, 9999)
        self.jobs: dict[str, SimJob] = {}
        self.finished: dict[str, JobInfo] = {}
        self.last = time.time()
        for _ in range(n_jobs):
            self._spawn(age=self.rng.uniform(0, 1800))

    def _spawn(self, age: float = 0.0) -> None:
        r = self.rng
        profile = r.choices(list(PROFILE_WEIGHTS), weights=list(PROFILE_WEIGHTS.values()))[0]
        user, account = r.choice(USERS)
        jid = str(self.next_id)
        self.next_id += r.randint(1, 40)
        info = JobInfo(jid, user, account, "gpu" if profile == "bandwidth_hog" and r.random() < .5
                       else r.choice(PARTITIONS), r.choice(JOB_NAMES[profile]), "RUNNING")
        start = time.time() - age
        k = r.randint(1, N_OSTS)
        job = SimJob(info, profile, start, r.uniform(900, 7200) + age,
                     r.sample(range(N_OSTS), k), counters=JobCounters(jid))
        self.jobs[jid] = job

    def _advance(self, job: SimJob, dt: float, now: float) -> None:
        p = PROFILES[job.profile]
        r = self.rng
        # Slow sinusoidal phases plus noise, so charts look like real workloads.
        wave = 1.0 + 0.35 * math.sin(job.phase + (now - job.start) / 120)
        noise = lambda: max(0.0, r.gauss(1.0, 0.15))  # noqa: E731
        rb = p["read_Bps"] * wave * noise() * dt
        wb = p["write_Bps"] * wave * noise() * dt
        size = p["io_size"]
        c = job.counters
        c.read_bytes += int(rb)
        c.write_bytes += int(wb)
        c.read_ops += int(rb / (size * r.uniform(0.8, 1.2))) if rb else 0
        c.write_ops += int(wb / (size * r.uniform(0.8, 1.2))) if wb else 0
        for op, rate in p["md"].items():
            c.md_ops[op] += int(rate * wave * noise() * dt)

    def step(self) -> None:
        now = time.time()
        dt = (now - self.last) * self.time_scale
        self.last = now
        for jid, job in list(self.jobs.items()):
            if now - job.start > job.duration:
                self.finished[jid] = JobInfo(**{**job.info.__dict__, "state": "COMPLETED"})
                del self.jobs[jid]
                continue
            self._advance(job, dt, now)
        while len(self.jobs) < self.n_jobs:
            self._spawn()
        # Keep sacct history bounded.
        if len(self.finished) > 2000:
            for jid in list(self.finished)[:1000]:
                del self.finished[jid]

    # ---- the two "commands" the real collector would run ------------------------------

    def lctl_text(self) -> str:
        """Render current counters exactly like `lctl get_param mdt.* obdfilter.*`."""
        snap = f"{time.time():.9f} secs.nsecs"
        mdt = [f"mdt.{FS}-MDT0000.job_stats=", "job_stats:"]
        osts = {i: [f"obdfilter.{FS}-OST{i:04x}.job_stats=", "job_stats:"] for i in range(N_OSTS)}

        def stat(name, samples, unit="usecs", total=None):
            if total is None:
                return f"  {name + ':':<16} {{ samples: {samples:>11}, unit: {unit}, min: 1, max: 900, sum: {samples * 40} }}"
            mn = 4096 if samples else 0
            return f"  {name + ':':<16} {{ samples: {samples:>11}, unit: {unit}, min: {mn}, max: {8 * MiB if samples else 0}, sum: {total:>15} }}"

        lustre_name = {"stat": "getattr"}
        for jid, job in self.jobs.items():
            c = job.counters
            mdt += [f"- job_id:          {jid}", f"  snapshot_time:   {snap}"]
            for op, n in c.md_ops.items():
                mdt.append(stat(lustre_name.get(op, op), n))
            k = len(job.osts)
            for i in job.osts:
                osts[i] += [f"- job_id:          {jid}", f"  snapshot_time:   {snap}",
                            stat("read_bytes", c.read_ops // k, "bytes", c.read_bytes // k),
                            stat("write_bytes", c.write_ops // k, "bytes", c.write_bytes // k)]
        return "\n".join(mdt + [line for i in range(N_OSTS) for line in osts[i]]) + "\n"

    def job_info(self) -> dict[str, JobInfo]:
        info = {jid: j.info for jid, j in self.jobs.items()}
        info.update(self.finished)
        return info
