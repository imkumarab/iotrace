"""Detection rules. Each turns a job's I/O rates into a plain-language finding + fix.

Rules are pure functions of `JobRates`, so they behave the same whether the
numbers came from Prometheus or from the direct collector scrape.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from .config import Thresholds

CREATE_OPS = ("open", "mknod")


@dataclass
class JobRates:
    job_id: str
    user: str = "unknown"
    account: str = "unknown"
    partition: str = "unknown"
    job_name: str = ""
    read_Bps: float = 0.0
    write_Bps: float = 0.0
    read_iops: float = 0.0
    write_iops: float = 0.0
    md_ops: dict[str, float] = field(default_factory=dict)
    # Average total bandwidth over the sustain window (None if unknown).
    sustained_Bps: float | None = None

    @property
    def bandwidth(self) -> float:
        return self.read_Bps + self.write_Bps

    @property
    def iops(self) -> float:
        return self.read_iops + self.write_iops

    @property
    def md_total(self) -> float:
        return sum(self.md_ops.values())

    @property
    def avg_io_size(self) -> float:
        return self.bandwidth / self.iops if self.iops > 0 else 0.0

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(bandwidth_Bps=self.bandwidth, iops=self.iops,
                 md_ops_total=self.md_total, avg_io_size=self.avg_io_size)
        return d


@dataclass
class Finding:
    rule: str
    title: str
    severity: str          # "warning" | "critical"
    job_id: str
    user: str
    account: str
    explanation: str       # for admins: what is happening and why it hurts
    suggestion: str        # for the job owner: what to change
    value: float
    threshold: float

    def to_dict(self) -> dict:
        return asdict(self)


def human_bytes(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def _sev(value: float, threshold: float, t: Thresholds) -> str:
    return "critical" if value >= threshold * t.critical_factor else "warning"


def _finding(rule, title, j: JobRates, value, threshold, t, explanation, suggestion) -> Finding:
    return Finding(rule, title, _sev(value, threshold, t), j.job_id, j.user, j.account,
                   explanation, suggestion, round(value, 2), threshold)


def small_file_storm(j: JobRates, t: Thresholds) -> Finding | None:
    opens = sum(j.md_ops.get(op, 0.0) for op in CREATE_OPS)
    if opens < t.small_file_open_rate or j.avg_io_size > t.small_file_max_avg_io:
        return None
    return _finding(
        "small_file_storm", "Small-file storm", j, opens, t.small_file_open_rate, t,
        f"Job {j.job_id} ({j.user}) is opening or creating about {opens:,.0f} files per second "
        f"while each read/write averages only {human_bytes(j.avg_io_size)}. Every file costs "
        f"metadata server work, so this slows `ls`, `cd` and job start-up for everyone on the file system.",
        "Write fewer, larger files: pack outputs into one HDF5/NetCDF/Zarr file or a tar archive, "
        "aggregate per-rank output, or do the many-file work on node-local disk ($TMPDIR, /dev/shm) "
        "and copy one archive back at the end.",
    )


def metadata_flood(j: JobRates, t: Thresholds) -> Finding | None:
    total = j.md_total
    if total < t.metadata_ops_rate:
        return None
    top = sorted(j.md_ops.items(), key=lambda kv: -kv[1])[:3]
    mix = ", ".join(f"{op} {v:,.0f}/s" for op, v in top)
    stat_heavy = j.md_ops.get("stat", 0) >= 0.5 * total
    tip = ("It is mostly stat() calls, which usually means polling for files, `ls -l`/`find` "
           "in a loop, or Python/R importing many small modules from the shared file system. "
           if stat_heavy else "")
    return _finding(
        "metadata_flood", "Metadata flood", j, total, t.metadata_ops_rate, t,
        f"Job {j.job_id} ({j.user}) is sending {total:,.0f} metadata operations per second "
        f"to the metadata server ({mix}). {tip}The metadata server is shared, so this makes the "
        f"whole file system feel slow.",
        "Avoid checking files in a tight loop (sleep between checks or use job dependencies), "
        "list a directory once and reuse the result, use `lfs find` instead of `find`, and run "
        "Python environments from a container image or node-local copy instead of shared storage.",
    )


def low_avg_io_size(j: JobRates, t: Thresholds) -> Finding | None:
    if j.iops < t.low_io_min_iops or j.avg_io_size >= t.low_io_max_avg_io or j.iops == 0:
        return None
    return _finding(
        "low_avg_io_size", "Tiny I/O requests", j, j.iops, t.low_io_min_iops, t,
        f"Job {j.job_id} ({j.user}) issues {j.iops:,.0f} read/write requests per second but each "
        f"moves only {human_bytes(j.avg_io_size)} on average. Lustre is built for large transfers; "
        f"many tiny requests use up storage server time while moving little data.",
        "Read and write in bigger chunks (1 MiB or more): buffer output instead of writing each "
        "value, use collective MPI-IO or HDF5 chunking, and load small input files into memory once.",
    )


def bandwidth_hog(j: JobRates, t: Thresholds) -> Finding | None:
    sustained = j.sustained_Bps if j.sustained_Bps is not None else j.bandwidth
    if sustained < t.bandwidth_bytes_rate or j.bandwidth < t.bandwidth_bytes_rate:
        return None
    mins = t.bandwidth_sustain_s / 60
    return _finding(
        "bandwidth_hog", "Sustained bandwidth hog", j, sustained, t.bandwidth_bytes_rate, t,
        f"Job {j.job_id} ({j.user}) has averaged {human_bytes(sustained)}/s for the last "
        f"{mins:.0f} minutes (now {human_bytes(j.bandwidth)}/s read+write). That may be legitimate, "
        f"but it takes a large share of the storage bandwidth other jobs depend on.",
        "Check this is expected. If it is checkpointing, checkpoint less often or only what you need; "
        "if it re-reads the same input, stage it to node-local disk once. Striping wide files across "
        "more OSTs (`lfs setstripe -c`) spreads the load instead of saturating a few servers.",
    )


RULES = [small_file_storm, metadata_flood, low_avg_io_size, bandwidth_hog]


def evaluate(jobs: list[JobRates], t: Thresholds) -> list[Finding]:
    out = [f for j in jobs for rule in RULES if (f := rule(j, t))]
    out.sort(key=lambda f: (f.severity != "critical", -f.value / f.threshold))
    return out


def impact_score(j: JobRates, t: Thresholds) -> float:
    """Rough "how much is this job hurting storage" score for ranking (1.0 ~ at a threshold)."""
    return (j.bandwidth / t.bandwidth_bytes_rate
            + j.md_total / t.metadata_ops_rate
            + (j.iops / t.low_io_min_iops if j.avg_io_size < t.low_io_max_avg_io else 0.0))
