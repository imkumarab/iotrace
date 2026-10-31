"""IOTrace API + dashboard.

    GET /top-jobs        who is hurting storage right now
    GET /job/{id}        one job's I/O profile, history and findings
    GET /alerts          current rule findings (plus recently notified)
    GET /report/weekly   per-user / per-account usage over 7 days
    GET /health          data source status
    GET /                dashboard
"""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse

from ..config import Settings, load_settings
from ..notify import Notifier
from ..rules import evaluate, human_bytes, impact_score
from ..collector.slurm import SlurmResolver
from .sources import DirectSource, PrometheusSource, SlurmEnrichedSource

log = logging.getLogger("iotrace.api")
DASHBOARD = Path(__file__).resolve().parent.parent / "dashboard"
SORT_KEYS = {"impact", "bandwidth", "read", "write", "iops", "metadata"}


def make_source(s: Settings):
    if s.prometheus_url:
        src = PrometheusSource(s.prometheus_url, s.rate_window_s)
    else:
        src = DirectSource(s.collector_url, s.rate_window_s, s.direct_retention_s)
    resolver = SlurmResolver()
    if s.slurm_lookup != "off" and resolver.available:
        log.info("resolving unknown job owners with squeue/sacct on this host")
        return SlurmEnrichedSource(src, resolver.resolve)
    return src


def create_app(settings: Settings | None = None, source=None, notify_loop: bool = True) -> FastAPI:
    s = settings or load_settings()
    notifier = Notifier(s)
    stop = threading.Event()

    def get_source():
        if app.state.source is None:
            app.state.source = make_source(s)
        return app.state.source

    def loop():
        while not stop.wait(s.notify_interval_s):
            try:
                notifier.handle(evaluate(get_source().job_rates(s.thresholds.bandwidth_sustain_s),
                                         s.thresholds))
            except Exception:
                log.exception("alert evaluation failed")

    @asynccontextmanager
    async def lifespan(_app):
        get_source()
        if notify_loop:
            threading.Thread(target=loop, daemon=True, name="notifier").start()
        yield
        stop.set()

    app = FastAPI(title="IOTrace", version="0.1.0", lifespan=lifespan,
                  description="Job-aware storage observability for HPC")
    app.state.source = source
    app.state.notifier = notifier

    def rates():
        try:
            return get_source().job_rates(s.thresholds.bandwidth_sustain_s)
        except Exception as e:
            raise HTTPException(503, f"metrics source unavailable: {e}") from e

    @app.get("/health")
    def health():
        try:
            return get_source().health()
        except Exception as e:
            return {"source": "error", "collector_up": False, "last_error": str(e)}

    @app.get("/top-jobs")
    def top_jobs(limit: int = Query(20, ge=1, le=500), sort: str = "impact"):
        if sort not in SORT_KEYS:
            raise HTTPException(400, f"sort must be one of {sorted(SORT_KEYS)}")
        jobs = rates()
        findings = evaluate(jobs, s.thresholds)
        flags = defaultdict(list)
        for f in findings:
            flags[f.job_id].append({"rule": f.rule, "title": f.title, "severity": f.severity})
        key = {
            "impact": lambda j: impact_score(j, s.thresholds),
            "bandwidth": lambda j: j.bandwidth, "read": lambda j: j.read_Bps,
            "write": lambda j: j.write_Bps, "iops": lambda j: j.iops,
            "metadata": lambda j: j.md_total,
        }[sort]
        jobs.sort(key=key, reverse=True)
        rows = [{**j.to_dict(), "impact": round(impact_score(j, s.thresholds), 3),
                 "flags": flags.get(j.job_id, [])} for j in jobs[:limit]]
        return {
            "time": time.time(), "sort": sort, "window_s": s.rate_window_s,
            "summary": {
                "jobs": len(jobs),
                "read_Bps": sum(j.read_Bps for j in jobs),
                "write_Bps": sum(j.write_Bps for j in jobs),
                "iops": sum(j.iops for j in jobs),
                "md_ops": sum(j.md_total for j in jobs),
                "alerts": len(findings),
                "critical": sum(f.severity == "critical" for f in findings),
            },
            "jobs": rows,
        }

    @app.get("/job/{job_id}")
    def job(job_id: str, range_s: int = Query(1800, ge=60, le=7 * 86400), step_s: int = Query(30, ge=5)):
        now = {j.job_id: j for j in rates()}
        j = now.get(job_id)
        try:
            hist = get_source().job_history(job_id, range_s, step_s)
        except Exception as e:
            raise HTTPException(503, f"metrics source unavailable: {e}") from e
        if j is None and not any(v for series in hist.values() for _, v in series):
            raise HTTPException(404, f"no I/O seen for job {job_id}")
        return {
            "job_id": job_id,
            "active": j is not None,
            "current": j.to_dict() if j else None,
            "impact": round(impact_score(j, s.thresholds), 3) if j else 0.0,
            "findings": [f.to_dict() for f in evaluate([j], s.thresholds)] if j else [],
            "history": hist,
        }

    @app.get("/alerts")
    def alerts(severity: Optional[str] = None):  # Optional: FastAPI evaluates this on 3.9
        findings = [f.to_dict() for f in evaluate(rates(), s.thresholds)]
        if severity:
            findings = [f for f in findings if f["severity"] == severity]
        return {"time": time.time(), "count": len(findings), "alerts": findings,
                "recently_notified": notifier.history[-50:][::-1]}

    @app.get("/report/weekly")
    def weekly(days: int = Query(7, ge=1, le=31)):
        try:
            rows, covered = get_source().totals(days * 86400)
        except Exception as e:
            raise HTTPException(503, f"metrics source unavailable: {e}") from e
        fields = ("read_bytes", "write_bytes", "read_ops", "write_ops", "md_ops")

        def group(key):
            agg: dict[str, dict] = {}
            for r in rows:
                g = agg.setdefault(r.get(key) or "unknown", {key: r.get(key) or "unknown", "jobs": 0,
                                                              **{f: 0.0 for f in fields}})
                g["jobs"] += 1
                for f in fields:
                    g[f] += r.get(f, 0.0)
            out = sorted(agg.values(), key=lambda g: -(g["read_bytes"] + g["write_bytes"]))
            for g in out:
                g["total_human"] = human_bytes(g["read_bytes"] + g["write_bytes"])
            return out

        return {
            "days": days,
            "covered_s": round(covered),
            "note": None if covered >= days * 86400 * 0.95 else
            f"only {covered / 3600:.1f} h of history available; totals cover that period",
            "by_user": group("user"),
            "by_account": group("account"),
            "top_jobs": sorted(rows, key=lambda r: -(r.get("read_bytes", 0) + r.get("write_bytes", 0)))[:20],
        }

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(DASHBOARD / "index.html")

    return app
