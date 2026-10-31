"""Read and parse Lustre jobstats.

Only ever *reads* via `lctl get_param`; never sets anything on the file system.

Output of `lctl get_param obdfilter.*.job_stats` / `mdt.*.job_stats` looks like:

    obdfilter.scratch-OST0000.job_stats=
    job_stats:
    - job_id:          4211873
      snapshot_time:   1730368000.123456789 secs.nsecs
      read_bytes:      { samples:          12, unit: bytes, min:    4096, max: 1048576, sum:         8392704 }
      write_bytes:     { samples:           0, unit: bytes, min:       0, max:       0, sum:               0 }
      getattr:         { samples:           3, unit:  usecs, min:      10, max:      40, sum:              70 }

The per-job counters are cumulative and are dropped by Lustre after
`job_cleanup_interval` of inactivity; Prometheus' rate() copes with the resets.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field

# Lustre op name -> label we export. getattr is what users know as "stat".
MD_OPS = {
    "open": "open",
    "close": "close",
    "mknod": "mknod",
    "link": "link",
    "unlink": "unlink",
    "mkdir": "mkdir",
    "rmdir": "rmdir",
    "rename": "rename",
    "getattr": "stat",
    "setattr": "setattr",
    "getxattr": "getxattr",
    "setxattr": "setxattr",
    "statfs": "statfs",
    "sync": "sync",
    "samedir_rename": "rename",
    "crossdir_rename": "rename",
}

_TARGET_RE = re.compile(r"^(mdt|obdfilter)\.([\w-]+)\.job_stats=")
_JOB_RE = re.compile(r"^-\s*job_id:\s*(\S+)")
_STAT_RE = re.compile(
    r"^\s*(\w+):\s*\{\s*samples:\s*(\d+)\s*,\s*unit:\s*(\w+)"
    r"(?:\s*,\s*min:\s*(\d+)\s*,\s*max:\s*(\d+)\s*,\s*sum:\s*(\d+))?"
)


@dataclass
class JobCounters:
    """Cumulative counters for one job, summed over every target it touched."""

    job_id: str
    read_bytes: int = 0
    write_bytes: int = 0
    read_ops: int = 0
    write_ops: int = 0
    md_ops: dict[str, int] = field(default_factory=lambda: defaultdict(int))

    def add(self, other: "JobCounters") -> None:
        self.read_bytes += other.read_bytes
        self.write_bytes += other.write_bytes
        self.read_ops += other.read_ops
        self.write_ops += other.write_ops
        for op, n in other.md_ops.items():
            self.md_ops[op] += n


def parse_job_stats(text: str) -> dict[str, JobCounters]:
    """Parse one or many `lctl get_param *.job_stats` blocks; sum per job across targets.

    OST getattr/setattr/statfs are counted with metadata, since they are still
    metadata-style RPCs the job is generating.
    """
    jobs: dict[str, JobCounters] = {}
    current: JobCounters | None = None

    def flush():
        if current is not None:
            jobs.setdefault(current.job_id, JobCounters(current.job_id)).add(current)

    for raw in text.splitlines():
        line = raw.rstrip()
        if not line or _TARGET_RE.match(line) or line.strip() == "job_stats:":
            continue
        m = _JOB_RE.match(line.strip())
        if m:
            flush()
            current = JobCounters(m.group(1))
            continue
        if current is None:
            continue
        m = _STAT_RE.match(line)
        if not m:
            continue
        name, samples, _unit, _mn, _mx, total = m.groups()
        samples = int(samples)
        if name == "read_bytes":
            current.read_ops += samples
            current.read_bytes += int(total or 0)
        elif name == "write_bytes":
            current.write_ops += samples
            current.write_bytes += int(total or 0)
        elif name in MD_OPS:
            current.md_ops[MD_OPS[name]] += samples
    flush()
    return jobs


def slurm_job_id(job_id: str) -> str | None:
    """Return the Slurm job id behind a Lustre job_id, or None if it is not one.

    Handles plain `jobid_var=SLURM_JOB_ID` ("4211873") and common jobid_name
    schemes like "%j.%u" ("4211873.alice") or array/step forms ("4211873_7", "4211873.0").
    """
    m = re.match(r"^(\d+)(?:[._:@-].*)?$", job_id)
    return m.group(1) if m else None


class LctlReader:
    """Reads live jobstats. Read-only: only `lctl get_param` is ever executed."""

    PARAMS = ("mdt.*.job_stats", "obdfilter.*.job_stats")

    def __init__(self, lctl: str = "lctl", timeout: float = 20.0):
        self.lctl = shutil.which(lctl) or lctl
        self.timeout = timeout

    def read(self) -> str:
        out = []
        for param in self.PARAMS:
            proc = subprocess.run(
                [self.lctl, "get_param", param],
                capture_output=True, text=True, timeout=self.timeout,
            )
            # An MDS has no obdfilter params and an OSS no mdt params; that is fine.
            if proc.returncode == 0:
                out.append(proc.stdout)
        return "\n".join(out)
