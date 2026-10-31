"""Map Slurm job ids to user / account / partition via squeue and sacct (read-only)."""

from __future__ import annotations

import shutil
import subprocess
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class JobInfo:
    job_id: str
    user: str = "unknown"
    account: str = "unknown"
    partition: str = "unknown"
    job_name: str = ""
    state: str = "UNKNOWN"


UNKNOWN = JobInfo(job_id="")


def parse_pipe_table(text: str) -> dict[str, JobInfo]:
    """Parse `id|user|account|partition|name|state` lines (squeue -o / sacct -P)."""
    out = {}
    for line in text.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 6 or not parts[0]:
            continue
        jid = parts[0].split(".")[0]
        # Array tasks show as 123_4; Lustre sees the task's own SLURM_JOB_ID, keep both.
        out[jid] = JobInfo(jid, parts[1] or "unknown", parts[2] or "unknown",
                           parts[3] or "unknown", parts[4], parts[5].split()[0] if parts[5] else "UNKNOWN")
    return out


class SlurmResolver:
    """Resolve ids with squeue (running jobs), falling back to sacct (finished jobs).

    Results are cached for `ttl` seconds so a busy cluster is not hammered.
    """

    def __init__(self, ttl: float = 60.0, timeout: float = 15.0):
        self.ttl = ttl
        self.timeout = timeout
        self._cache: dict[str, tuple[float, JobInfo]] = {}
        self.squeue = shutil.which("squeue")
        self.sacct = shutil.which("sacct")

    def _run(self, cmd: list[str]) -> str:
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout)
            return p.stdout if p.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            return ""

    def resolve(self, job_ids: list[str]) -> dict[str, JobInfo]:
        now = time.time()
        result, missing = {}, []
        for jid in job_ids:
            hit = self._cache.get(jid)
            if hit and now - hit[0] < self.ttl:
                result[jid] = hit[1]
            else:
                missing.append(jid)
        if missing and self.squeue:
            found = parse_pipe_table(self._run(
                [self.squeue, "-h", "-a", "-t", "all", "-o", "%A|%u|%a|%P|%j|%T"]))
            for jid in missing:
                if jid in found:
                    result[jid] = found[jid]
        still = [j for j in missing if j not in result]
        if still and self.sacct:
            for i in range(0, len(still), 500):  # keep the command line short
                chunk = still[i:i + 500]
                found = parse_pipe_table(self._run(
                    [self.sacct, "-n", "-P", "-X", "-j", ",".join(chunk),
                     "-o", "JobIDRaw,User,Account,Partition,JobName,State"]))
                result.update({j: found[j] for j in chunk if j in found})
        if len(self._cache) > 50_000:
            self._cache.clear()
        for jid in missing:
            info = result.setdefault(jid, JobInfo(jid))
            self._cache[jid] = (now, info)
        return result

    @property
    def available(self) -> bool:
        return bool(self.squeue or self.sacct)
