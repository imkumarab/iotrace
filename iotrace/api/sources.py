"""Where the API gets numbers from.

PrometheusSource  - PromQL against a Prometheus that scrapes the collector (production).
DirectSource      - scrapes the collector itself and keeps a short in-memory history,
                    so the API works with no Prometheus or Docker at all (laptop / quick demo).

Both return the same shapes: `JobRates` for "now", and time series for one job.
"""

from __future__ import annotations

import threading
import time
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque

import httpx
from prometheus_client.parser import text_string_to_metric_families

from ..collector.lustre import slurm_job_id
from ..rules import JobRates

ID_LABELS = ("job_id", "user", "account", "partition", "job_name")
DATA = {
    "read_Bps": "iotrace_job_read_bytes_total",
    "write_Bps": "iotrace_job_write_bytes_total",
    "read_iops": "iotrace_job_read_ops_total",
    "write_iops": "iotrace_job_write_ops_total",
}
MD = "iotrace_job_metadata_ops_total"
SERIES = ("read_Bps", "write_Bps", "read_iops", "write_iops", "md_ops")


def _merge(jobs: dict[str, JobRates], labels: dict, attr: str, value: float, op: str | None = None):
    jid = labels.get("job_id")
    if not jid:
        return
    j = jobs.get(jid)
    if j is None:
        j = jobs[jid] = JobRates(**{k: labels.get(k, "unknown") or "" for k in ID_LABELS})
    if op is not None:
        j.md_ops[op] = j.md_ops.get(op, 0.0) + value
    elif attr == "sustained_Bps":
        j.sustained_Bps = (j.sustained_Bps or 0.0) + value
    else:
        setattr(j, attr, getattr(j, attr) + value)


class PrometheusSource:
    def __init__(self, url: str, window_s: int = 60, timeout: float = 15.0):
        self.url = url.rstrip("/")
        self.window = f"{max(window_s, 30)}s"
        self.client = httpx.Client(timeout=timeout)

    def _query(self, q: str) -> list[dict]:
        r = self.client.get(f"{self.url}/api/v1/query", params={"query": q})
        r.raise_for_status()
        return r.json()["data"]["result"]

    def _range(self, q: str, start: float, end: float, step: int) -> list[dict]:
        r = self.client.get(f"{self.url}/api/v1/query_range",
                            params={"query": q, "start": start, "end": end, "step": step})
        r.raise_for_status()
        return r.json()["data"]["result"]

    def job_rates(self, sustain_s: int = 300) -> list[JobRates]:
        by = ",".join(ID_LABELS)
        jobs: dict[str, JobRates] = {}
        for attr, metric in DATA.items():
            for s in self._query(f"sum by ({by}) (rate({metric}[{self.window}]))"):
                _merge(jobs, s["metric"], attr, float(s["value"][1]))
        for s in self._query(f"sum by ({by},op) (rate({MD}[{self.window}]))"):
            _merge(jobs, s["metric"], "", float(s["value"][1]), op=s["metric"].get("op", "other"))
        # 0, not None: None would make the rule fall back to the instantaneous rate.
        for j in jobs.values():
            j.sustained_Bps = 0.0
        # Separate queries: rate() drops __name__, so read+write in one selector would
        # collide on identical label sets and Prometheus rejects the query.
        for metric in (DATA["read_Bps"], DATA["write_Bps"]):
            # The job must have existed a whole window ago to count as "sustained".
            q = (f"sum by ({by}) (rate({metric}[{sustain_s}s])) "
                 f"and on(job_id) ({metric} offset {sustain_s}s)")
            for s in self._query(q):
                if s["metric"].get("job_id") in jobs:
                    _merge(jobs, s["metric"], "sustained_Bps", float(s["value"][1]))
        return list(jobs.values())

    def _history(self, sel: str, range_s: int, step_s: int) -> dict[str, list]:
        end = time.time()
        # A longer range needs a wider rate() window or sparse steps fall between samples.
        win = f"{max(int(self.window[:-1]), 2 * step_s)}s"
        out = {}
        for attr, metric in {**DATA, "md_ops": MD}.items():
            res = self._range(f"sum(rate({metric}{sel}[{win}]))", end - range_s, end, step_s)
            out[attr] = [(float(t), float(v)) for t, v in res[0]["values"]] if res else []
        return out

    def job_history(self, job_id: str, range_s: int = 1800, step_s: int = 30) -> dict[str, list]:
        return self._history(f'{{job_id="{_esc(job_id)}"}}', range_s, step_s)

    def cluster_history(self, range_s: int = 3600, step_s: int = 60) -> dict[str, list]:
        """All jobs together: what the file system as a whole is doing."""
        return self._history("", range_s, step_s)

    def totals(self, range_s: int) -> tuple[list[dict], float]:
        """Per-job totals over the range (bytes, ops). Returns (rows, covered_seconds)."""
        by = ",".join(ID_LABELS)
        rng = f"{int(range_s)}s"
        rows: dict[str, dict] = {}
        names = {**{k: v for k, v in DATA.items()}, "md_ops": MD}
        keys = {"read_Bps": "read_bytes", "write_Bps": "write_bytes", "read_iops": "read_ops",
                "write_iops": "write_ops", "md_ops": "md_ops"}
        for attr, metric in names.items():
            for s in self._query(f"sum by ({by}) (increase({metric}[{rng}]))"):
                m = s["metric"]
                row = rows.setdefault(m.get("job_id", ""), {k: m.get(k, "") for k in ID_LABELS})
                row[keys[attr]] = row.get(keys[attr], 0.0) + float(s["value"][1])
        return list(rows.values()), float(range_s)

    def health(self) -> dict:
        # `up` covers collectors that are unreachable, not just ones whose lctl read failed.
        res = self._query('min by (instance) (up{job="iotrace"} * on(instance) group_left '
                          'iotrace_collector_up or up{job="iotrace"})')
        up = {s["metric"].get("instance", "?"): float(s["value"][1]) > 0 for s in res}
        return {"source": "prometheus", "url": self.url, "collectors": up,
                "collector_up": bool(up) and all(up.values())}


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


class DirectSource:
    """Scrape the collector's /metrics on a timer and compute rates in memory."""

    def __init__(self, url: str, window_s: int = 60, retention_s: int = 6 * 3600,
                 scrape_s: float = 10.0, start: bool = True):
        # One collector per MDS/OSS: "mds1:9105,oss1:9105" or full URLs.
        self.urls = [normalize_url(u) for u in (url.split(",") if isinstance(url, str) else url)
                     if u.strip()]
        self.window = window_s
        self.retention = retention_s
        self.scrape_s = scrape_s
        self.client = httpx.Client(timeout=10.0)
        self._lock = threading.Lock()
        # (metric, frozen labels incl. instance) -> deque[(t, value)]
        self.samples: dict[tuple, deque] = defaultdict(deque)
        self.last_ok: dict[str, float] = {u: 0.0 for u in self.urls}
        self.last_error: dict[str, str] = {}
        if start:
            threading.Thread(target=self._loop, daemon=True, name="direct-scrape").start()

    # -- ingestion ---------------------------------------------------------------------
    def ingest(self, text: str, now: float | None = None, instance: str = "") -> None:
        """Store one scrape. `instance` keeps the same job on different servers apart."""
        now = time.time() if now is None else now
        with self._lock:
            for fam in text_string_to_metric_families(text):
                for s in fam.samples:
                    if not s.name.startswith("iotrace_job_") or not s.name.endswith("_total"):
                        continue
                    key = (s.name, tuple(sorted({**s.labels, "instance": instance}.items())))
                    self.samples[key].append((now, float(s.value)))
            cutoff = now - self.retention
            for key in list(self.samples):
                dq = self.samples[key]
                while dq and dq[0][0] < cutoff:
                    dq.popleft()
                if not dq:
                    del self.samples[key]
            self.last_ok[instance] = now

    def _loop(self):
        while True:
            for url in self.urls:
                try:
                    r = self.client.get(url)
                    r.raise_for_status()
                    self.ingest(r.text, instance=url)
                    self.last_error.pop(url, None)
                except Exception as e:  # collector may be starting up or down
                    self.last_error[url] = str(e)
            time.sleep(self.scrape_s)

    # -- maths -------------------------------------------------------------------------
    @staticmethod
    def _increase(points: list[tuple[float, float]]) -> float:
        inc, prev = 0.0, None
        for _, v in points:
            if prev is not None:
                inc += v - prev if v >= prev else v  # counter reset
            prev = v
        return inc

    def _rate(self, dq, start: float, end: float) -> float:
        pts = [p for p in dq if start <= p[0] <= end]
        if len(pts) < 2 or pts[-1][0] - pts[0][0] <= 0:
            return 0.0
        return self._increase(pts) / (pts[-1][0] - pts[0][0])

    def _items(self):
        with self._lock:
            return [(k, list(v)) for k, v in self.samples.items()]

    def job_rates(self, sustain_s: int = 300, now: float | None = None) -> list[JobRates]:
        now = time.time() if now is None else now
        jobs: dict[str, JobRates] = {}
        name_to_attr = {v: k for k, v in DATA.items()}
        for (name, labels), pts in self._items():
            if pts[-1][0] < now - 3 * self.scrape_s - self.window:
                continue  # job gone from jobstats
            lab = dict(labels)
            r = self._rate(pts, now - self.window - self.scrape_s, now)
            if name == MD:
                _merge(jobs, lab, "", r, op=lab.get("op", "other"))
            elif name in name_to_attr:
                attr = name_to_attr[name]
                _merge(jobs, lab, attr, r)
                if attr in ("read_Bps", "write_Bps"):
                    # Only call it sustained once we have actually watched the whole window.
                    seen = pts[0][0] <= now - sustain_s + self.scrape_s
                    _merge(jobs, lab, "sustained_Bps", self._rate(pts, now - sustain_s, now) if seen else 0.0)
        return list(jobs.values())

    def job_history(self, job_id: str, range_s: int = 1800, step_s: int = 30,
                    now: float | None = None) -> dict[str, list]:
        return self._history(lambda lab: lab.get("job_id") == job_id, range_s, step_s, now)

    def cluster_history(self, range_s: int = 3600, step_s: int = 60,
                        now: float | None = None) -> dict[str, list]:
        return self._history(lambda lab: True, range_s, step_s, now)

    def _history(self, match, range_s: int, step_s: int, now: float | None) -> dict[str, list]:
        now = time.time() if now is None else now
        name_to_attr = {**{v: k for k, v in DATA.items()}, MD: "md_ops"}
        times = [now - range_s + i * step_s for i in range(range_s // step_s + 1)]
        out = {k: [0.0] * len(times) for k in SERIES}
        win = max(self.window, step_s)
        first = float("inf")
        for (name, labels), pts in self._items():
            if name not in name_to_attr or not match(dict(labels)):
                continue
            first = min(first, pts[0][0])
            attr = name_to_attr[name]
            # Prefix sums of the reset-aware increase, then O(log n) per output point.
            ts = [p[0] for p in pts]
            inc = [0.0]
            for (_, a), (_, b) in zip(pts, pts[1:]):
                inc.append(inc[-1] + (b - a if b >= a else b))
            for i, t in enumerate(times):
                lo, hi = bisect_left(ts, t - win), bisect_right(ts, t) - 1
                if hi > lo and ts[hi] > ts[lo]:
                    out[attr][i] += (inc[hi] - inc[lo]) / (ts[hi] - ts[lo])
        # Like Prometheus, return no points from before the data starts.
        return {k: [(t, v) for t, v in zip(times, vals) if t >= first + step_s]
                for k, vals in out.items()}

    def totals(self, range_s: int, now: float | None = None) -> tuple[list[dict], float]:
        now = time.time() if now is None else now
        keys = {DATA["read_Bps"]: "read_bytes", DATA["write_Bps"]: "write_bytes",
                DATA["read_iops"]: "read_ops", DATA["write_iops"]: "write_ops", MD: "md_ops"}
        rows: dict[str, dict] = {}
        oldest = now
        for (name, labels), pts in self._items():
            if name not in keys:
                continue
            pts = [p for p in pts if p[0] >= now - range_s]
            if not pts:
                continue
            oldest = min(oldest, pts[0][0])
            lab = dict(labels)
            row = rows.setdefault(lab.get("job_id", ""), {k: lab.get(k, "") for k in ID_LABELS})
            row[keys[name]] = row.get(keys[name], 0.0) + self._increase(pts)
        return list(rows.values()), now - oldest

    def health(self) -> dict:
        fresh = 3 * self.scrape_s + 5
        up = {u: time.time() - self.last_ok.get(u, 0.0) < fresh for u in self.urls}
        return {"source": "direct", "collectors": up, "collector_up": bool(up) and all(up.values()),
                "last_error": "; ".join(f"{u}: {e}" for u, e in self.last_error.items())}


class SlurmEnrichedSource:
    """Wraps a source and fills in user/account/partition the collectors could not.

    Lustre servers rarely have a Slurm client, so collectors there export
    user="unknown"; the API host (a login/admin node) usually can run squeue/sacct.
    """

    def __init__(self, inner, resolver):
        self.inner, self.resolver = inner, resolver

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def _lookup(self, job_ids) -> dict:
        ids = sorted({sid for j in job_ids if (sid := slurm_job_id(j))})
        return self.resolver(ids) if ids else {}

    def job_rates(self, *a, **kw) -> list[JobRates]:
        jobs = self.inner.job_rates(*a, **kw)
        info = self._lookup(j.job_id for j in jobs if j.user in ("", "unknown"))
        for j in jobs:
            ji = info.get(slurm_job_id(j.job_id) or "")
            if ji and ji.user != "unknown":
                j.user, j.account, j.partition = ji.user, ji.account, ji.partition
                j.job_name = j.job_name or ji.job_name
        return jobs

    def totals(self, *a, **kw):
        rows, covered = self.inner.totals(*a, **kw)
        info = self._lookup(r["job_id"] for r in rows if r.get("user") in ("", "unknown", None))
        for r in rows:
            ji = info.get(slurm_job_id(r.get("job_id", "")) or "")
            if ji and ji.user != "unknown":
                r.update(user=ji.user, account=ji.account, partition=ji.partition,
                         job_name=r.get("job_name") or ji.job_name)
        return rows, covered


def normalize_url(u: str) -> str:
    """'oss1:9105' -> 'http://oss1:9105/metrics'."""
    u = u.strip()
    if "://" not in u:
        u = "http://" + u
    if u.count("/") == 2:
        u += "/metrics"
    return u
