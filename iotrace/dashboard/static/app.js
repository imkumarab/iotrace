"use strict";
/* IOTrace dashboard. Plain JS, no external assets; works under a strict CSP
   (no inline scripts/styles: dynamic sizes are set through element.style). */
(() => {
  const $ = id => document.getElementById(id);
  const NS = "http://www.w3.org/2000/svg";
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const UNITS = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
  function bytes(n) { n = +n || 0; let i = 0; while (Math.abs(n) >= 1024 && i < UNITS.length - 1) { n /= 1024; i++; } return (i ? n.toFixed(n < 10 ? 2 : n < 100 ? 1 : 0) : n.toFixed(0)) + " " + UNITS[i]; }
  const rate = n => bytes(n) + "/s";
  function num(n) { n = +n || 0; const a = Math.abs(n); return a >= 1e9 ? (n / 1e9).toFixed(1) + "G" : a >= 1e6 ? (n / 1e6).toFixed(1) + "M" : a >= 1e4 ? (n / 1e3).toFixed(1) + "k" : Math.round(n).toLocaleString(); }
  const clock = t => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const clockS = t => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const stamp = t => new Date(t * 1000).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });
  const store = { get(k, d) { try { const v = localStorage.getItem("iotrace." + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
                  set(k, v) { try { localStorage.setItem("iotrace." + k, JSON.stringify(v)); } catch (e) { /* private mode */ } } };

  const state = {
    me: null, sees_all: false, view: "overview", jobs: [], summary: null, alerts: null, health: null,
    tlRange: store.get("tlRange", 3600), jobRange: store.get("jobRange", 3600),
    sort: store.get("sort", { k: "impact", dir: -1 }), page: 0, pageSize: 50,
    f: { q: "", user: "", account: "", partition: "", issues: false },
    a: { sev: "", rule: "", q: "" }, r: { days: 7, by: "user", data: null },
    hide: new Set(store.get("hide", [])), job: null, jobData: null, timer: null,
  };

  // ------------------------------------------------------------------ api
  async function api(path, opts = {}) {
    const r = await fetch(path, { credentials: "same-origin", ...opts,
      headers: { "X-IOTrace": "1", ...(opts.body ? { "Content-Type": "application/json" } : {}) } });
    if (r.status === 401) {
      location.replace("/login?expired=1&next=" + encodeURIComponent(location.pathname + location.hash));
      throw new Error("signed out");
    }
    if (!r.ok) {
      let d = ""; try { d = (await r.json()).detail; } catch (e) { /* not json */ }
      throw new Error(d || `${path}: HTTP ${r.status}`);
    }
    return r.json();
  }
  const post = (path, body) => api(path, { method: "POST", body: JSON.stringify(body || {}) });

  function toast(text, err) {
    const t = document.createElement("div");
    t.className = "toast" + (err ? " err" : ""); t.textContent = text;
    $("toasts").appendChild(t); setTimeout(() => t.remove(), 3500);
  }
  function showErr(e) { $("err").classList.toggle("hidden", !e); $("err").textContent = e ? (e.message || String(e)) : ""; }
  function setWidths(root) { root.querySelectorAll("[data-w]").forEach(el => { el.style.width = Math.max(0, Math.min(100, +el.dataset.w)) + "%"; }); }
  function pressed(group, attr, val) { group.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset[attr] === String(val)))); }

  // ------------------------------------------------------------------ charts
  function niceMax(v) { if (v <= 0) return 1; const p = Math.pow(10, Math.floor(Math.log10(v))); const m = v / p; return (m <= 1 ? 1 : m <= 2 ? 2 : m <= 5 ? 5 : 10) * p; }

  /* series: [{key, label, cls, data: [[t, v], ...]}]; fmt formats y values. */
  function lineChart(host, series, fmt) {
    let svg = host.querySelector("svg");
    if (!svg) {
      svg = document.createElementNS(NS, "svg"); host.appendChild(svg);
      const tip = document.createElement("div"); tip.className = "tip hidden"; host.appendChild(tip);
      svg.addEventListener("mousemove", e => hover(host, e));
      svg.addEventListener("mouseleave", () => { host.querySelector(".tip").classList.add("hidden"); const g = svg.querySelector(".hov"); if (g) g.innerHTML = ""; });
    }
    const W = Math.max(svg.clientWidth || host.clientWidth || 600, 200), H = svg.clientHeight || 190;
    const P = { l: 62, r: 10, t: 8, b: 22 };
    const vis = series.filter(s => !state.hide.has(s.key) && s.data.length);
    const all = vis.flatMap(s => s.data);
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    if (!all.length) {
      svg.innerHTML = `<text class="axis" x="${W / 2}" y="${H / 2}" text-anchor="middle">No data for this period yet</text>`;
      host._c = null; return;
    }
    const t0 = Math.min(...all.map(p => p[0])), t1 = Math.max(...all.map(p => p[0]));
    const vmax = niceMax(Math.max(...all.map(p => p[1])) * 1.05);
    const x = t => P.l + (W - P.l - P.r) * (t1 > t0 ? (t - t0) / (t1 - t0) : 0.5);
    const y = v => H - P.b - (H - P.t - P.b) * v / vmax;
    let g = "";
    for (let i = 0; i <= 4; i++) {
      const v = vmax * i / 4, yy = y(v).toFixed(1);
      g += `<line class="grid" x1="${P.l}" x2="${W - P.r}" y1="${yy}" y2="${yy}"/><text class="axis" x="${P.l - 6}" y="${+yy + 3}" text-anchor="end">${esc(fmt(v))}</text>`;
    }
    const span = t1 - t0, fmtT = span > 86400 ? stamp : span < 600 ? clockS : clock;
    for (let i = 0; i <= 4; i++) {
      const t = t0 + (t1 - t0) * i / 4;
      g += `<text class="axis" x="${x(t).toFixed(1)}" y="${H - 6}" text-anchor="${i === 0 ? "start" : i === 4 ? "end" : "middle"}">${esc(fmtT(t))}</text>`;
    }
    for (const s of vis) {
      const d = s.data.map((p, i) => `${i ? "L" : "M"}${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join("");
      g += `<path class="area ${s.cls}" d="${d}L${x(s.data[s.data.length - 1][0]).toFixed(1)},${y(0)}L${x(s.data[0][0]).toFixed(1)},${y(0)}Z"/>`;
      g += `<path class="ln ${s.cls}" d="${d}"/>`;
    }
    g += `<g class="hov"></g><rect x="${P.l}" y="${P.t}" width="${W - P.l - P.r}" height="${H - P.t - P.b}" fill="transparent"/>`;
    svg.innerHTML = g;
    host._c = { vis, x, y, t0, t1, P, W, H, fmt, fmtT };
  }

  function hover(host, e) {
    const c = host._c; if (!c) return;
    const svg = host.querySelector("svg"), box = svg.getBoundingClientRect();
    const px = (e.clientX - box.left) * (c.W / box.width);
    const t = c.t0 + (c.t1 - c.t0) * Math.max(0, Math.min(1, (px - c.P.l) / (c.W - c.P.l - c.P.r)));
    const pts = c.vis.map(s => {
      let best = s.data[0];
      for (const p of s.data) if (Math.abs(p[0] - t) < Math.abs(best[0] - t)) best = p;
      return { s, p: best };
    });
    const tx = c.x(pts[0].p[0]);
    let g = `<line class="cross" x1="${tx}" x2="${tx}" y1="${c.P.t}" y2="${c.H - c.P.b}"/>`;
    for (const { s, p } of pts) g += `<circle class="pt ${s.cls}" cx="${c.x(p[0])}" cy="${c.y(p[1])}" r="4"/>`;
    svg.querySelector(".hov").innerHTML = g;
    const tip = host.querySelector(".tip");
    tip.innerHTML = `<div class="t">${esc(new Date(pts[0].p[0] * 1000).toLocaleString())}</div>` +
      pts.map(({ s, p }) => `<div class="r"><i class="bg-${s.cls.slice(2)}"></i>${esc(s.label)}<b>${esc(c.fmt(p[1]))}</b></div>`).join("");
    tip.classList.remove("hidden");
    const hostBox = host.getBoundingClientRect(), left = e.clientX - hostBox.left;
    tip.style.left = (left > hostBox.width - 190 ? left - tip.offsetWidth - 12 : left + 12) + "px";
    tip.style.top = Math.max(0, e.clientY - hostBox.top - 20) + "px";
  }

  function legend(el, items, redraw) {
    el.innerHTML = items.map(i => `<label><input type="checkbox" data-k="${i.key}" ${state.hide.has(i.key) ? "" : "checked"}><i class="bg-${i.cls.slice(2)}"></i>${esc(i.label)}</label>`).join("");
    el.querySelectorAll("input").forEach(cb => cb.addEventListener("change", () => {
      cb.checked ? state.hide.delete(cb.dataset.k) : state.hide.add(cb.dataset.k);
      store.set("hide", [...state.hide]); redraw();
    }));
  }

  // ------------------------------------------------------------------ routing
  function route() {
    const parts = location.hash.replace(/^#\/?/, "").split("/");
    const view = ["overview", "jobs", "alerts", "reports"].includes(parts[0]) ? parts[0] : "overview";
    state.view = view;
    document.querySelectorAll("[data-view-panel]").forEach(s => s.classList.toggle("hidden", s.dataset.viewPanel !== view));
    document.querySelectorAll(".tab").forEach(t => t.setAttribute("aria-selected", String(t.dataset.view === view)));
    const job = view === "jobs" && parts[1] ? decodeURIComponent(parts[1]) : null;
    if (job) openJob(job); else closeJob(false);
    render();
    if (view === "overview") loadTimeline();
    if (view === "reports") loadReport();
  }
  const go = h => { if (location.hash !== h) location.hash = h; else route(); };

  // ------------------------------------------------------------------ refresh
  async function refresh() {
    try {
      const [top, al, health] = await Promise.all([api("/top-jobs?limit=1000&sort=impact"), api("/alerts"), api("/health")]);
      state.jobs = top.jobs; state.summary = top.summary; state.alerts = al; state.health = health;
      showErr(null);
      $("src").innerHTML = `<span class="dot ${health.collector_up ? "ok" : "bad"}"></span>${esc(health.source || "")}`;
      $("src").title = health.collector_up ? "All collectors reporting" : "A collector is not reporting: " + (health.last_error || "");
      $("updated").textContent = "updated " + new Date().toLocaleTimeString();
      const n = al.count; $("alert-count").textContent = n; $("alert-count").classList.toggle("hidden", !n);
      render();
      if (state.view === "overview") loadTimeline();
      if (state.view === "reports") loadReport();
      if (state.job) loadJob();
    } catch (e) { if (e.message !== "signed out") showErr(e); }
  }
  function schedule() {
    clearInterval(state.timer);
    const s = +$("refresh").value; store.set("refresh", s);
    if (s) state.timer = setInterval(() => { if (!document.hidden) refresh(); }, s * 1000);
  }

  function render() {
    if (!state.summary) return;
    if (state.view === "overview") renderOverview();
    if (state.view === "jobs") renderJobs();
    if (state.view === "alerts") renderAlerts();
  }

  // ------------------------------------------------------------------ overview
  function renderOverview() {
    const s = state.summary;
    const tiles = [
      ["Active jobs", s.jobs, "", "impact"], ["Read", rate(s.read_Bps), "read", "read_Bps"],
      ["Write", rate(s.write_Bps), "write", "write_Bps"], ["Data IOPS", num(s.iops), "iops", "iops"],
      ["Metadata ops/s", num(s.md_ops), "md", "md_ops_total"],
      ["Open alerts", s.alerts + (s.critical ? ` · ${s.critical} critical` : ""), "", "#alerts"],
    ];
    $("tiles").innerHTML = tiles.map(([k, v, c, target]) =>
      `<button class="tile" data-t="${target}"><div class="k">${c ? `<i class="bg-${c}"></i>` : ""}${esc(k)}</div><div class="v num">${esc(v)}</div></button>`).join("");
    $("tiles").querySelectorAll(".tile").forEach(b => b.addEventListener("click", () => {
      const t = b.dataset.t;
      if (t === "#alerts") return go("#/alerts");
      state.sort = { k: t, dir: -1 }; store.set("sort", state.sort); go("#/jobs");
    }));
    const top = state.jobs.slice(0, 6), maxI = Math.max(1, ...top.map(j => j.impact));
    $("ov-top").innerHTML = top.length ? top.map(j => `<li class="clickable" tabindex="0" data-job="${esc(j.job_id)}">
        <span><b>${esc(j.job_id)}</b> <span class="muted">${esc(j.job_name)} · ${esc(j.user)}</span></span>
        <span class="num">${j.impact.toFixed(2)}</span>
        <span class="hbar"><i data-w="${100 * j.impact / maxI}"></i></span></li>`).join("")
      : `<li class="empty">No job I/O seen yet.</li>`;
    const byRule = {};
    for (const a of state.alerts.alerts) { const r = byRule[a.rule] || (byRule[a.rule] = { title: a.title, n: 0, crit: 0 }); r.n++; if (a.severity === "critical") r.crit++; }
    const rules = Object.entries(byRule).sort((a, b) => b[1].n - a[1].n), maxR = Math.max(1, ...rules.map(r => r[1].n));
    $("ov-rules").innerHTML = rules.length ? rules.map(([rule, r]) => `<li class="clickable" tabindex="0" data-rule="${esc(rule)}">
        <span><b>${esc(r.title)}</b> ${r.crit ? `<span class="tag critical">${r.crit} critical</span>` : ""}</span>
        <span class="num">${r.n}</span><span class="hbar ${r.crit ? "crit" : "warn"}"><i data-w="${100 * r.n / maxR}"></i></span></li>`).join("")
      : `<li class="empty">No open alerts. Storage looks healthy.</li>`;
    setWidths($("view-overview"));
  }

  async function loadTimeline() {
    try {
      const d = await api(`/timeline?range_s=${state.tlRange}`);
      state.tl = d.series; drawTimeline();
    } catch (e) { if (e.message !== "signed out") showErr(e); }
  }
  function drawTimeline() {
    const s = state.tl; if (!s) return;
    const bw = [{ key: "read", label: "Read", cls: "s-read", data: s.read_Bps }, { key: "write", label: "Write", cls: "s-write", data: s.write_Bps }];
    legend($("tl-legend"), bw, drawTimeline);
    lineChart($("tl-bw"), bw, rate);
    lineChart($("tl-iops"), [{ key: "iops", label: "IOPS", cls: "s-iops",
      data: s.read_iops.map((p, i) => [p[0], p[1] + ((s.write_iops[i] || [0, 0])[1])]) }], num);
    lineChart($("tl-md"), [{ key: "md", label: "Metadata ops/s", cls: "s-md", data: s.md_ops }], num);
  }

  // ------------------------------------------------------------------ jobs
  function fillSelect(el, label, values, cur) {
    el.innerHTML = `<option value="">All ${label}</option>` + values.map(v => `<option ${v === cur ? "selected" : ""}>${esc(v)}</option>`).join("");
  }
  function filtered() {
    const f = state.f, q = f.q.toLowerCase();
    return state.jobs.filter(j => (!q || `${j.job_id} ${j.job_name} ${j.user} ${j.account}`.toLowerCase().includes(q))
      && (!f.user || j.user === f.user) && (!f.account || j.account === f.account)
      && (!f.partition || j.partition === f.partition) && (!f.issues || j.flags.some(x => !x.acknowledged)));
  }
  function renderJobs() {
    const uniq = k => [...new Set(state.jobs.map(j => j[k]))].sort();
    fillSelect($("f-user"), "users", uniq("user"), state.f.user);
    fillSelect($("f-account"), "accounts", uniq("account"), state.f.account);
    fillSelect($("f-partition"), "partitions", uniq("partition"), state.f.partition);
    $("f-user").classList.toggle("hidden", !state.sees_all);
    const { k, dir } = state.sort;
    const rows = filtered().sort((a, b) => {
      const x = a[k], y = b[k];
      return (typeof x === "number" ? x - y : String(x).localeCompare(String(y), undefined, { numeric: true })) * dir;
    });
    document.querySelectorAll("#jobs-table th[data-k]").forEach(th =>
      th.setAttribute("aria-sort", th.dataset.k === k ? (dir > 0 ? "ascending" : "descending") : "none"));
    const pages = Math.max(1, Math.ceil(rows.length / state.pageSize));
    state.page = Math.min(state.page, pages - 1);
    const page = rows.slice(state.page * state.pageSize, (state.page + 1) * state.pageSize);
    const maxI = Math.max(1, ...state.jobs.map(j => j.impact));
    $("f-count").textContent = `${rows.length} of ${state.jobs.length} jobs`;
    $("pg-info").textContent = rows.length ? `${state.page * state.pageSize + 1}–${state.page * state.pageSize + page.length} of ${rows.length}` : "";
    $("pg-prev").disabled = state.page === 0; $("pg-next").disabled = state.page >= pages - 1;
    $("jobs-rows").innerHTML = page.length ? page.map(j => `
      <tr tabindex="0" data-job="${esc(j.job_id)}" class="${j.job_id === state.job ? "sel" : ""}">
        <td class="l"><span class="jid">${esc(j.job_id)}</span><div class="small muted">${esc(j.job_name)}</div></td>
        <td class="l">${esc(j.user)}<div class="small muted">${esc(j.account)}</div></td>
        <td class="l">${esc(j.partition)}</td>
        <td>${rate(j.read_Bps)}</td><td>${rate(j.write_Bps)}</td><td>${num(j.iops)}</td>
        <td>${j.iops ? bytes(j.avg_io_size) : "–"}</td><td>${num(j.md_ops_total)}</td>
        <td><span class="ibar"><i data-w="${100 * j.impact / maxI}"></i></span>${j.impact.toFixed(2)}</td>
        <td class="l">${j.flags.map(x => `<span class="tag ${x.acknowledged ? "ack" : x.severity}" title="${x.acknowledged ? "acknowledged" : x.severity}">${esc(x.title)}</span>`).join("")}</td>
      </tr>`).join("") : `<tr><td colspan="10" class="empty">${state.jobs.length ? "No jobs match these filters." : "No job I/O seen yet. Is the collector running?"}</td></tr>`;
    setWidths($("jobs-rows"));
  }
  function jobsCSV() {
    const cols = ["job_id", "job_name", "user", "account", "partition", "read_Bps", "write_Bps", "iops", "avg_io_size", "md_ops_total", "impact"];
    download(`iotrace-jobs-${new Date().toISOString().slice(0, 16)}.csv`,
      toCSV(filtered(), [...cols, "issues"], j => [...cols.map(c => j[c]), j.flags.map(f => f.title).join("; ")]));
  }

  // ------------------------------------------------------------------ job drawer
  function openJob(id) {
    if (state.job !== id) { state.job = id; state.jobData = null; $("d-title").textContent = "Job " + id; $("d-sub").textContent = "loading…"; $("d-kv").innerHTML = ""; $("d-findings").innerHTML = ""; }
    $("scrim").classList.remove("hidden"); $("drawer").classList.remove("hidden");
    pressed($("d-range"), "r", state.jobRange);
    loadJob();
  }
  function closeJob(nav = true) {
    state.job = null; $("scrim").classList.add("hidden"); $("drawer").classList.add("hidden");
    if (nav && location.hash.startsWith("#/jobs/")) go("#/jobs");
  }
  async function loadJob() {
    const id = state.job; if (!id) return;
    try {
      const d = await api(`/job/${encodeURIComponent(id)}?range_s=${state.jobRange}&step_s=15`);
      if (state.job !== id) return;
      state.jobData = d; drawJob();
    } catch (e) {
      if (e.message === "signed out") return;
      $("d-sub").textContent = e.message; $("d-kv").innerHTML = ""; $("d-findings").innerHTML = "";
    }
  }
  function drawJob() {
    const d = state.jobData, c = d.current || {};
    $("d-title").textContent = `Job ${d.job_id}` + (c.job_name ? ` · ${c.job_name}` : "");
    $("d-sub").textContent = d.active ? `${c.user} · ${c.account} · ${c.partition}` : "No longer running; history only";
    $("d-kv").innerHTML = d.active ? [
      ["Read", rate(c.read_Bps)], ["Write", rate(c.write_Bps)], ["IOPS", num(c.iops)],
      ["Avg I/O", c.iops ? bytes(c.avg_io_size) : "–"], ["Metadata", num(c.md_ops_total) + "/s"],
      ["Top metadata ops", Object.entries(c.md_ops || {}).sort((a, b) => b[1] - a[1]).slice(0, 3).map(([k, v]) => `${k} ${num(v)}`).join(", ") || "–"],
      ["Impact", d.impact.toFixed(2)],
    ].map(([k, v]) => `<div><span>${esc(k)}</span><b class="num">${esc(v)}</b></div>`).join("") : "";
    $("d-findings").innerHTML = d.findings.length ? d.findings.map((f, i) => findingHTML(f, i)).join("")
      : (d.active ? `<div class="finding" data-ok><div class="h"><span class="tag ok">Healthy</span>No storage problems detected for this job.</div></div>` : "");
    wireFindings($("d-findings"), d.findings);
    const h = d.history;
    lineChart($("d-bw"), [{ key: "read", label: "Read", cls: "s-read", data: h.read_Bps }, { key: "write", label: "Write", cls: "s-write", data: h.write_Bps }], rate);
    lineChart($("d-iops"), [{ key: "riops", label: "Read IOPS", cls: "s-read", data: h.read_iops }, { key: "wiops", label: "Write IOPS", cls: "s-write", data: h.write_iops }], num);
    lineChart($("d-md"), [{ key: "md", label: "Metadata ops/s", cls: "s-md", data: h.md_ops }], num);
  }
  function findingHTML(f, i) {
    const a = f.acknowledged;
    const acts = state.me.role === "admin"
      ? (a ? `<button class="btn sm" data-act="unack" data-i="${i}">Undo acknowledge</button>` : `<button class="btn sm" data-act="ack" data-i="${i}">Acknowledge…</button>`)
      : "";
    return `<div class="finding ${f.severity}">
      <div class="h"><span class="tag ${a ? "ack" : f.severity}">${a ? "acknowledged" : f.severity}</span><b>${esc(f.title)}</b>
        <span class="push"></span>${acts}<button class="btn sm" data-act="draft" data-i="${i}">Message for user…</button></div>
      <div>${esc(f.explanation)}</div><div class="fix"><b>Suggested fix:</b> ${esc(f.suggestion)}</div>
      ${a ? `<div class="small muted">Acknowledged by ${esc(a.by)} until ${esc(new Date(a.until * 1000).toLocaleString())}${a.note ? ": " + esc(a.note) : ""}</div>` : ""}
    </div>`;
  }
  function wireFindings(root, list) {
    root.querySelectorAll("[data-act]").forEach(b => b.addEventListener("click", () => {
      const f = list[+b.dataset.i];
      if (b.dataset.act === "ack") ackDialog(f);
      if (b.dataset.act === "unack") unack(f);
      if (b.dataset.act === "draft") draftDialog(f);
    }));
  }

  // ------------------------------------------------------------------ alerts
  function renderAlerts() {
    const al = state.alerts, A = state.a, q = A.q.toLowerCase();
    const rules = [...new Map([...al.alerts, ...al.acknowledged].map(a => [a.rule, a.title])).entries()];
    $("a-rule").innerHTML = `<option value="">All alert types</option>` + rules.map(([r, t]) => `<option value="${esc(r)}" ${r === A.rule ? "selected" : ""}>${esc(t)}</option>`).join("");
    const keep = a => (!A.sev || a.severity === A.sev) && (!A.rule || a.rule === A.rule)
      && (!q || `${a.job_id} ${a.user} ${a.account}`.toLowerCase().includes(q));
    const open = al.alerts.filter(keep), acked = al.acknowledged.filter(keep);
    $("a-count").textContent = `${open.length} open · ${acked.length} acknowledged`;
    $("a-list").innerHTML = open.length ? open.map((a, i) => alertHTML(a, i, "o")).join("") : `<div class="empty">No open alerts match. Storage looks healthy.</div>`;
    $("a-acked-sum").textContent = `Acknowledged (${acked.length})`;
    $("a-acked").innerHTML = acked.length ? acked.map((a, i) => alertHTML(a, i, "a")).join("") : `<div class="empty">Nothing acknowledged.</div>`;
    const sent = al.recently_notified || [];
    $("a-sent-wrap").classList.toggle("hidden", state.me.role !== "admin");
    $("a-sent").innerHTML = sent.length ? sent.map(n => `<div class="alert"><div class="t"><span class="tag ${n.severity}">${esc(n.severity)}</span>${esc(n.title)}
        <span class="small muted">job ${esc(n.job_id)} · ${esc(n.user)} · notified ${esc(new Date(n.time * 1000).toLocaleString())}</span></div></div>`).join("")
      : `<div class="empty">No notifications sent yet.</div>`;
    const wire = (root, list) => root.querySelectorAll("[data-act]").forEach(b => b.addEventListener("click", () => {
      const a = list[+b.dataset.i];
      ({ ack: ackDialog, unack, draft: draftDialog, open: x => go("#/jobs/" + encodeURIComponent(x.job_id)) })[b.dataset.act](a);
    }));
    wire($("a-list"), open); wire($("a-acked"), acked);
  }
  function alertHTML(a, i) {
    const ack = a.acknowledged, admin = state.me.role === "admin";
    return `<div class="alert ${ack ? "acked" : ""}">
      <div class="t"><span class="tag ${ack ? "ack" : a.severity}">${ack ? "acknowledged" : a.severity}</span>${esc(a.title)}
        <span class="small muted">job ${esc(a.job_id)} · ${esc(a.user)} / ${esc(a.account)}</span></div>
      <p>${esc(a.explanation)}</p>
      <p class="fix"><b>Fix:</b> ${esc(a.suggestion)}</p>
      ${ack ? `<p class="small muted">Acknowledged by ${esc(ack.by)} until ${esc(new Date(ack.until * 1000).toLocaleString())}${ack.note ? ": " + esc(ack.note) : ""}</p>` : ""}
      <div class="acts"><div class="row">
        <button class="btn sm" data-act="open" data-i="${i}">Open job</button>
        <button class="btn sm" data-act="draft" data-i="${i}">Message…</button></div>
        ${admin ? (ack ? `<button class="btn sm" data-act="unack" data-i="${i}">Undo acknowledge</button>`
                       : `<button class="btn sm" data-act="ack" data-i="${i}">Acknowledge…</button>`) : ""}
      </div></div>`;
  }

  // ------------------------------------------------------------------ dialogs
  function modal(title, bodyHTML, actions) {
    $("m-title").textContent = title; $("m-body").innerHTML = bodyHTML; $("m-acts").innerHTML = "";
    for (const [label, cls, fn] of actions) {
      const b = document.createElement("button"); b.className = "btn " + cls; b.textContent = label;
      b.addEventListener("click", async () => { if (fn) { b.disabled = true; const keep = await fn(); b.disabled = false; if (keep) return; } closeModal(); });
      $("m-acts").appendChild(b);
    }
    $("modal").classList.remove("hidden");
    const first = $("m-body").querySelector("input,select,textarea") || $("m-acts").lastChild; first && first.focus();
  }
  function closeModal() { $("modal").classList.add("hidden"); }

  function ackDialog(f) {
    modal(`Acknowledge "${f.title}" on job ${f.job_id}`,
      `<p class="muted">Hides the alert and stops notifications for this job and rule until the snooze ends.</p>
       <div class="field"><label for="m-h">Snooze for</label><select id="m-h"><option value="4">4 hours</option><option value="24" selected>24 hours</option>
       <option value="72">3 days</option><option value="168">7 days</option></select></div>
       <div class="field"><label for="m-n">Note (optional)</label><input type="text" id="m-n" maxlength="500" placeholder="e.g. contacted user, expected checkpoint"></div>`,
      [["Cancel", "", null], ["Acknowledge", "primary", async () => {
        try {
          await post("/alerts/ack", { job_id: f.job_id, rule: f.rule, hours: +$("m-h").value, note: $("m-n").value });
          toast("Alert acknowledged"); refresh();
        } catch (e) { toast(e.message, true); return true; }
      }]]);
  }
  async function unack(f) {
    try { await post("/alerts/unack", { job_id: f.job_id, rule: f.rule }); toast("Acknowledgement removed"); refresh(); }
    catch (e) { toast(e.message, true); }
  }
  function draftDialog(f) {
    const text = `Hi ${f.user},\n\nYour job ${f.job_id} is slowing down the shared file system for you and other users.\n\n` +
      `${f.title}: ${f.explanation}\n\nWhat usually fixes it:\n${f.suggestion}\n\nYour job has not been touched. Reply if you'd like help.\n\n-- HPC storage team`;
    modal(`Message for ${f.user}`, `<textarea id="m-t" aria-label="Message text">${esc(text)}</textarea>`,
      [["Close", "", null], ["Copy to clipboard", "primary", async () => { await copy($("m-t")); return true; }]]);
  }
  async function copy(textarea) {
    try {
      if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(textarea.value);
      else { textarea.select(); document.execCommand("copy"); }   // plain http: no Clipboard API
      toast("Copied");
    } catch (e) { textarea.select(); toast("Press Ctrl+C to copy", true); }
  }

  // ------------------------------------------------------------------ reports
  async function loadReport() {
    try { state.r.data = await api(`/report/weekly?days=${state.r.days}`); renderReport(); }
    catch (e) { if (e.message !== "signed out") showErr(e); }
  }
  function renderReport() {
    const d = state.r.data; if (!d) return;
    const by = state.r.by, rows = by === "user" ? d.by_user : d.by_account;
    $("r-col").textContent = by === "user" ? "User" : "Account";
    $("r-note").classList.toggle("hidden", !d.note && d.scope !== "own");
    $("r-note").textContent = [d.scope === "own" ? "Showing your own usage only." : "", d.note ? `Note: ${d.note}.` : ""].join(" ");
    const tot = rows.reduce((s, r) => s + r.read_bytes + r.write_bytes, 0) || 1;
    $("r-rows").innerHTML = rows.length ? rows.map(r => {
      const t = r.read_bytes + r.write_bytes;
      return `<tr><td class="l"><b>${esc(r[by])}</b></td><td>${r.jobs}</td><td>${bytes(r.read_bytes)}</td><td>${bytes(r.write_bytes)}</td>
        <td class="l"><span class="ibar"><i data-w="${100 * t / tot}"></i></span>${(100 * t / tot).toFixed(1)}%</td>
        <td>${num(r.read_ops + r.write_ops)}</td><td>${num(r.md_ops)}</td></tr>`;
    }).join("") : `<tr><td colspan="7" class="empty">No usage recorded for this period.</td></tr>`;
    setWidths($("r-rows"));
  }
  function reportCSV() {
    const d = state.r.data; if (!d) return;
    const by = state.r.by, rows = by === "user" ? d.by_user : d.by_account;
    download(`iotrace-usage-by-${by}-${d.days}d.csv`, toCSV(rows, [by, "jobs", "read_bytes", "write_bytes", "read_ops", "write_ops", "md_ops"],
      r => [r[by], r.jobs, Math.round(r.read_bytes), Math.round(r.write_bytes), Math.round(r.read_ops), Math.round(r.write_ops), Math.round(r.md_ops)]));
  }

  // ------------------------------------------------------------------ csv
  function toCSV(rows, header, pick) {
    const cell = v => { const s = String(v ?? ""); return /[",\n]/.test(s) || /^[=+\-@]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
    return [header, ...rows.map(pick)].map(r => r.map(cell).join(",")).join("\n") + "\n";
  }
  function download(name, text) {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([text], { type: "text/csv" })); a.download = name;
    document.body.appendChild(a); a.click(); setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  }

  // ------------------------------------------------------------------ wiring
  function wire() {
    document.querySelectorAll(".tab").forEach(t => t.addEventListener("click", () => go("#/" + t.dataset.view)));
    $("refresh").value = String(store.get("refresh", 10)); $("refresh").addEventListener("change", schedule);
    $("logout").addEventListener("click", async () => { try { await post("/auth/logout"); } catch (e) { /* ignore */ } location.replace("/login?signedout=1"); });
    $("tl-range").addEventListener("click", e => { const b = e.target.closest("button"); if (!b) return; state.tlRange = +b.dataset.r; store.set("tlRange", state.tlRange); pressed($("tl-range"), "r", state.tlRange); loadTimeline(); });
    pressed($("tl-range"), "r", state.tlRange);
    $("d-range").addEventListener("click", e => { const b = e.target.closest("button"); if (!b) return; state.jobRange = +b.dataset.r; store.set("jobRange", state.jobRange); pressed($("d-range"), "r", state.jobRange); loadJob(); });
    const openRow = el => { const r = el.closest("[data-job]"); if (r) go("#/jobs/" + encodeURIComponent(r.dataset.job)); };
    $("jobs-rows").addEventListener("click", e => openRow(e.target));
    $("ov-top").addEventListener("click", e => openRow(e.target));
    $("ov-rules").addEventListener("click", e => { const r = e.target.closest("[data-rule]"); if (r) { state.a.rule = r.dataset.rule; go("#/alerts"); } });
    for (const id of ["jobs-rows", "ov-top", "ov-rules"]) $(id).addEventListener("keydown", e => { if (e.key === "Enter") e.target.click(); });
    document.querySelectorAll("#jobs-table th[data-k]").forEach(th => th.addEventListener("click", () => {
      const k = th.dataset.k; state.sort = { k, dir: state.sort.k === k ? -state.sort.dir : (["job_id", "user", "partition"].includes(k) ? 1 : -1) };
      store.set("sort", state.sort); renderJobs();
    }));
    const fset = (key, val) => { state.f[key] = val; state.page = 0; renderJobs(); };
    $("f-q").addEventListener("input", e => fset("q", e.target.value));
    for (const k of ["user", "account", "partition"]) $("f-" + k).addEventListener("change", e => fset(k, e.target.value));
    $("f-issues").addEventListener("change", e => fset("issues", e.target.checked));
    $("f-clear").addEventListener("click", () => { state.f = { q: "", user: "", account: "", partition: "", issues: false }; $("f-q").value = ""; $("f-issues").checked = false; state.page = 0; renderJobs(); });
    $("pg-prev").addEventListener("click", () => { state.page--; renderJobs(); });
    $("pg-next").addEventListener("click", () => { state.page++; renderJobs(); });
    $("jobs-csv").addEventListener("click", jobsCSV);
    $("a-sev").addEventListener("click", e => { const b = e.target.closest("button"); if (!b) return; state.a.sev = b.dataset.s; pressed($("a-sev"), "s", state.a.sev); renderAlerts(); });
    $("a-rule").addEventListener("change", e => { state.a.rule = e.target.value; renderAlerts(); });
    $("a-q").addEventListener("input", e => { state.a.q = e.target.value; renderAlerts(); });
    $("r-days").addEventListener("click", e => { const b = e.target.closest("button"); if (!b) return; state.r.days = +b.dataset.d; pressed($("r-days"), "d", state.r.days); loadReport(); });
    $("r-by").addEventListener("click", e => { const b = e.target.closest("button"); if (!b) return; state.r.by = b.dataset.b; pressed($("r-by"), "b", state.r.by); renderReport(); });
    $("r-csv").addEventListener("click", reportCSV);
    $("d-close").addEventListener("click", () => closeJob());
    $("scrim").addEventListener("click", () => closeJob());
    document.addEventListener("keydown", e => {
      if (e.key !== "Escape") return;
      if (!$("modal").classList.contains("hidden")) closeModal(); else if (state.job) closeJob();
    });
    $("modal").addEventListener("click", e => { if (e.target === $("modal")) closeModal(); });
    let rt; window.addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(() => { drawTimeline(); if (state.jobData) drawJob(); }, 150); });
    window.addEventListener("hashchange", route);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  }

  async function start() {
    try {
      const me = await api("/auth/me");
      state.me = me.user; state.sees_all = me.sees_all;
      $("uname").textContent = me.user.name; $("avatar").textContent = me.user.name.slice(0, 2);
      $("urole").textContent = me.user.role; $("urole").classList.toggle("admin", me.user.role === "admin");
      $("logout").classList.toggle("hidden", me.auth === "none");
      if (!me.sees_all) { $("scope-note").textContent = "You are seeing your own jobs. Admins see the whole cluster."; $("scope-note").classList.remove("hidden"); }
    } catch (e) { if (e.message !== "signed out") showErr(e); return; }
    wire(); route(); schedule(); await refresh();
  }
  start();
})();
