"""IOTrace API + dashboard.

    POST /auth/login      sign in (sets an HttpOnly session cookie)
    POST /auth/logout     sign out
    GET  /auth/me         who am I
    GET  /top-jobs        who is hurting storage right now
    GET  /job/{id}        one job's I/O profile, history and findings
    GET  /timeline        whole file system throughput over time
    GET  /alerts          current rule findings, with acknowledgements
    POST /alerts/ack      admin: acknowledge (snooze) an alert; /alerts/unack undoes it
    GET  /report/weekly   per-user / per-account usage
    GET  /health          status (details only when signed in)
    GET  /                dashboard (redirects to /login when not signed in)

Admins see every job. Other users see only their own jobs unless user_scope = "all".
State-changing requests must carry the header `X-IOTrace: 1` (CSRF protection: a
cross-site form cannot set custom headers).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .. import __version__
from ..auth import Authenticator, User
from ..collector.slurm import SlurmResolver
from ..config import Settings, load_settings
from ..notify import Notifier
from ..rules import JobRates, evaluate, human_bytes, impact_score
from .sources import DirectSource, PrometheusSource, SlurmEnrichedSource

log = logging.getLogger("iotrace.api")
DASHBOARD = Path(__file__).resolve().parent.parent / "dashboard"
SORT_KEYS = {"impact", "bandwidth", "read", "write", "iops", "metadata"}
COOKIE = "iotrace_session"
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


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


class LoginBody(BaseModel):
    username: str
    password: str


class AckBody(BaseModel):
    job_id: str
    rule: str
    hours: float = 24.0
    note: str = ""


class AckStore:
    """Acknowledged (snoozed) alerts, keyed by job and rule; kept in state_dir if set."""

    def __init__(self, state_dir: str = ""):
        self.path = Path(state_dir) / "acks.json" if state_dir else None
        self._lock = threading.Lock()
        self.acks: dict[str, dict] = {}
        if self.path and self.path.exists():
            try:
                self.acks = json.loads(self.path.read_text())
            except ValueError:
                log.warning("ignoring unreadable %s", self.path)

    def _save(self) -> None:
        if self.path:
            try:
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.acks))
                tmp.replace(self.path)
            except OSError as e:
                log.warning("could not save acknowledgements: %s", e)

    def active(self, now: float | None = None) -> dict[str, dict]:
        now = time.time() if now is None else now
        with self._lock:
            expired = [k for k, a in self.acks.items() if a["until"] <= now]
            for k in expired:
                del self.acks[k]
            if expired:
                self._save()
            return dict(self.acks)

    def ack(self, job_id: str, rule: str, by: str, hours: float, note: str) -> dict:
        now = time.time()
        a = {"until": now + hours * 3600, "by": by, "at": now, "note": note[:500]}
        with self._lock:
            self.acks[f"{job_id}|{rule}"] = a
            self._save()
        return a

    def unack(self, job_id: str, rule: str) -> bool:
        with self._lock:
            found = self.acks.pop(f"{job_id}|{rule}", None) is not None
            self._save()
        return found


def create_app(settings: Settings | None = None, source=None, notify_loop: bool = True,
               authenticator: Authenticator | None = None) -> FastAPI:
    s = settings or load_settings()
    auth = authenticator or Authenticator(s)
    notifier = Notifier(s)
    acks = AckStore(s.state_dir)
    stop = threading.Event()
    if not auth.enabled:
        log.warning("IOTRACE_AUTH=none: the dashboard has no login")
    elif not s.secret_key:
        log.warning("no IOTRACE_SECRET_KEY set: everyone is signed out when the API restarts")

    def get_source():
        if app.state.source is None:
            app.state.source = make_source(s)
        return app.state.source

    def loop():
        while not stop.wait(s.notify_interval_s):
            try:
                snoozed = acks.active()
                findings = [f for f in evaluate(get_source().job_rates(s.thresholds.bandwidth_sustain_s),
                                                s.thresholds)
                            if f"{f.job_id}|{f.rule}" not in snoozed]
                notifier.handle(findings)
            except Exception:
                log.exception("alert evaluation failed")

    @asynccontextmanager
    async def lifespan(_app):
        get_source()
        if notify_loop:
            threading.Thread(target=loop, daemon=True, name="notifier").start()
        yield
        stop.set()

    app = FastAPI(title="IOTrace", version=__version__, lifespan=lifespan,
                  description="Job-aware storage observability for HPC",
                  # The interactive API docs would bypass the login page; only without auth.
                  docs_url=None if auth.enabled else "/docs", redoc_url=None,
                  openapi_url=None if auth.enabled else "/openapi.json")
    app.state.source = source
    app.state.notifier = notifier
    app.state.acks = acks
    app.mount("/static", StaticFiles(directory=DASHBOARD / "static"), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        h = resp.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "same-origin")
        if not request.url.path.startswith(("/docs", "/openapi")):
            h.setdefault("Content-Security-Policy", CSP)
        # Static files revalidate (ETag) so an upgrade never runs old JS against a new API.
        h.setdefault("Cache-Control", "no-cache" if request.url.path.startswith("/static") else "no-store")
        return resp

    # ---------------------------------------------------------------- auth helpers
    def session_user(request: Request) -> User | None:
        if not auth.enabled:
            return User("admin", "admin", "none")
        return auth.validate(request.cookies.get(COOKIE))

    def current_user(request: Request) -> User:
        u = session_user(request)
        if u is None:
            raise HTTPException(401, "login required")
        return u

    def admin_user(u: User = Depends(current_user)) -> User:
        if not u.is_admin:
            raise HTTPException(403, "admins only")
        return u

    def csrf(request: Request) -> None:
        if request.headers.get("x-iotrace") != "1":
            raise HTTPException(403, "missing X-IOTrace header")
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            raise HTTPException(403, "cross-origin request refused")

    def sees_all(u: User) -> bool:
        return u.is_admin or s.user_scope == "all"

    def visible(jobs: list[JobRates], u: User) -> list[JobRates]:
        return jobs if sees_all(u) else [j for j in jobs if j.user == u.name]

    def rates() -> list[JobRates]:
        try:
            return get_source().job_rates(s.thresholds.bandwidth_sustain_s)
        except Exception as e:
            raise HTTPException(503, f"metrics source unavailable: {e}") from e

    # ---------------------------------------------------------------- auth routes
    @app.post("/auth/login", dependencies=[Depends(csrf)])
    def login(body: LoginBody, request: Request):
        if not auth.enabled:
            return {"user": session_user(request).to_dict()}
        name = body.username.strip()
        keys = [f"ip:{request.client.host if request.client else '?'}", f"user:{name.lower()}"]
        wait = auth.limiter.locked_for(keys)
        if wait:
            return JSONResponse({"detail": f"Too many failed attempts. Try again in {wait // 60 + 1} min."},
                                status_code=429, headers={"Retry-After": str(wait)})
        user = auth.login(name, body.password)
        if user is None:
            auth.limiter.failed(keys)
            log.warning("failed login for %r from %s", name, keys[0][3:])
            raise HTTPException(401, "Invalid username or password")
        auth.limiter.succeeded(keys[1])
        log.info("login %s (%s, %s)", user.name, user.role, user.source)
        resp = JSONResponse({"user": user.to_dict()})
        resp.set_cookie(COOKIE, auth.sessions.issue(user), max_age=auth.sessions.ttl, httponly=True,
                        samesite="lax", secure=s.cookie_secure, path="/")
        return resp

    @app.post("/auth/logout", dependencies=[Depends(csrf)])
    def logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @app.get("/auth/me")
    def me(u: User = Depends(current_user)):
        return {"user": u.to_dict(), "auth": s.auth, "sees_all": sees_all(u),
                "session_hours": s.session_hours}

    # ---------------------------------------------------------------- data routes
    @app.get("/health")
    def health(request: Request):
        try:
            h = get_source().health()
        except Exception as e:
            h = {"source": "error", "collector_up": False, "last_error": str(e)}
        if session_user(request) is None:   # no hostnames or errors for anonymous callers
            return {"status": "ok" if h.get("collector_up") else "degraded"}
        return h

    @app.get("/top-jobs")
    def top_jobs(limit: int = Query(20, ge=1, le=1000), sort: str = "impact",
                 u: User = Depends(current_user)):
        if sort not in SORT_KEYS:
            raise HTTPException(400, f"sort must be one of {sorted(SORT_KEYS)}")
        jobs = visible(rates(), u)
        findings = evaluate(jobs, s.thresholds)
        snoozed = acks.active()
        flags = defaultdict(list)
        for f in findings:
            flags[f.job_id].append({"rule": f.rule, "title": f.title, "severity": f.severity,
                                    "acknowledged": f"{f.job_id}|{f.rule}" in snoozed})
        key = {
            "impact": lambda j: impact_score(j, s.thresholds),
            "bandwidth": lambda j: j.bandwidth, "read": lambda j: j.read_Bps,
            "write": lambda j: j.write_Bps, "iops": lambda j: j.iops,
            "metadata": lambda j: j.md_total,
        }[sort]
        jobs.sort(key=key, reverse=True)
        rows = [{**j.to_dict(), "impact": round(impact_score(j, s.thresholds), 3),
                 "flags": flags.get(j.job_id, [])} for j in jobs[:limit]]
        open_findings = [f for f in findings if f"{f.job_id}|{f.rule}" not in snoozed]
        return {
            "time": time.time(), "sort": sort, "window_s": s.rate_window_s,
            "scope": "all" if sees_all(u) else "own",
            "summary": {
                "jobs": len(jobs),
                "read_Bps": sum(j.read_Bps for j in jobs),
                "write_Bps": sum(j.write_Bps for j in jobs),
                "iops": sum(j.iops for j in jobs),
                "md_ops": sum(j.md_total for j in jobs),
                "alerts": len(open_findings),
                "critical": sum(f.severity == "critical" for f in open_findings),
            },
            "jobs": rows,
        }

    @app.get("/job/{job_id}")
    def job(job_id: str, range_s: int = Query(1800, ge=60, le=7 * 86400),
            step_s: int = Query(30, ge=5), u: User = Depends(current_user)):
        j = {x.job_id: x for x in visible(rates(), u)}.get(job_id)
        if j is None and not sees_all(u):
            raise HTTPException(404, f"no I/O seen for job {job_id}")   # not yours, or finished
        step_s = max(step_s, range_s // 300)   # at most ~300 points per series
        try:
            hist = get_source().job_history(job_id, range_s, step_s)
        except Exception as e:
            raise HTTPException(503, f"metrics source unavailable: {e}") from e
        if j is None and not any(v for series in hist.values() for _, v in series):
            raise HTTPException(404, f"no I/O seen for job {job_id}")
        snoozed = acks.active()
        return {
            "job_id": job_id,
            "active": j is not None,
            "current": j.to_dict() if j else None,
            "impact": round(impact_score(j, s.thresholds), 3) if j else 0.0,
            "findings": [{**f.to_dict(), "acknowledged": snoozed.get(f"{f.job_id}|{f.rule}")}
                         for f in evaluate([j], s.thresholds)] if j else [],
            "history": hist,
            "step_s": step_s,
        }

    @app.get("/timeline")
    def timeline(range_s: int = Query(3600, ge=300, le=31 * 86400), u: User = Depends(current_user)):
        """Aggregate throughput of the whole file system; no per-user detail."""
        step_s = max(15, range_s // 240)
        try:
            return {"range_s": range_s, "step_s": step_s,
                    "series": get_source().cluster_history(range_s, step_s)}
        except Exception as e:
            raise HTTPException(503, f"metrics source unavailable: {e}") from e

    @app.get("/alerts")
    def alerts(severity: Optional[str] = None,  # Optional: FastAPI evaluates this on 3.9
               u: User = Depends(current_user)):
        snoozed = acks.active()
        found = []
        for f in evaluate(visible(rates(), u), s.thresholds):
            d = f.to_dict()
            d["acknowledged"] = snoozed.get(f"{f.job_id}|{f.rule}")
            if not severity or d["severity"] == severity:
                found.append(d)
        open_ = [f for f in found if not f["acknowledged"]]
        return {"time": time.time(), "count": len(open_), "alerts": open_,
                "acknowledged": [f for f in found if f["acknowledged"]],
                "recently_notified": notifier.history[-50:][::-1] if u.is_admin else []}

    @app.post("/alerts/ack", dependencies=[Depends(csrf)])
    def ack(body: AckBody, u: User = Depends(admin_user)):
        if not 0 < body.hours <= 24 * 30:
            raise HTTPException(400, "hours must be between 0 and 720")
        a = acks.ack(body.job_id, body.rule, u.name, body.hours, body.note)
        log.info("%s acknowledged %s on job %s for %.0f h", u.name, body.rule, body.job_id, body.hours)
        return {"ok": True, "acknowledged": a}

    @app.post("/alerts/unack", dependencies=[Depends(csrf)])
    def unack(body: AckBody, u: User = Depends(admin_user)):
        return {"ok": acks.unack(body.job_id, body.rule)}

    @app.get("/report/weekly")
    def weekly(days: int = Query(7, ge=1, le=31), u: User = Depends(current_user)):
        try:
            rows, covered = get_source().totals(days * 86400)
        except Exception as e:
            raise HTTPException(503, f"metrics source unavailable: {e}") from e
        if not sees_all(u):
            rows = [r for r in rows if r.get("user") == u.name]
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
            "scope": "all" if sees_all(u) else "own",
            "note": None if covered >= days * 86400 * 0.95 else
            "only " + (f"{covered / 3600:.1f} h" if covered >= 3600 else f"{covered / 60:.0f} min")
            + " of history available; totals cover that period",
            "by_user": group("user"),
            "by_account": group("account"),
            "top_jobs": sorted(rows, key=lambda r: -(r.get("read_bytes", 0) + r.get("write_bytes", 0)))[:20],
        }

    # ---------------------------------------------------------------- pages
    @app.get("/", include_in_schema=False)
    def index(request: Request):
        if session_user(request) is None:
            return RedirectResponse("/login", status_code=303)
        return FileResponse(DASHBOARD / "index.html")

    @app.get("/login", include_in_schema=False)
    def login_page(request: Request):
        if session_user(request) is not None:
            return RedirectResponse("/", status_code=303)
        return FileResponse(DASHBOARD / "login.html")

    return app
