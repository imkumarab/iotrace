# IOTrace

Job-aware storage observability for HPC. IOTrace links Lustre I/O to the Slurm
jobs and users causing it, so an admin can see in seconds which job is hurting the
file system and why, with a plain-language explanation and a suggested fix.

```
 MDS / OSS                      admin box
┌──────────────────────┐      ┌────────────┐      ┌──────────────────────────┐
│ iotrace-collector    │ ───▶ │ Prometheus │ ───▶ │ iotrace-api + dashboard  │
│  lctl get_param      │      └────────────┘      │  /top-jobs /job/{id}     │
│   *.job_stats (RO)   │  (or scraped directly)   │  /alerts /report/weekly  │
│  squeue / sacct      │ ───────────────────────▶ │  rules → alerts → notify │
└──────────────────────┘                          └──────────────────────────┘
```

**MVP scope:** Lustre + Slurm, simulate mode for laptops, four detection rules,
web dashboard, admin and job-owner notifications.

**Status:** early prototype. Tested end to end with simulated data; not yet run against a
production Lustre file system. The dashboard requires a login, but is served over plain
HTTP; put it behind an HTTPS reverse proxy before exposing it beyond a trusted network.

## Installing on a cluster

`install.sh` sets everything up as systemd services. It needs Python >= 3.9 (RHEL/Rocky 8's
`python39` is enough) and never changes Lustre, Slurm, firewall or SELinux settings.

**1. Get the bundle.** On any machine with internet (Linux, macOS, or Git Bash on Windows):

```bash
bash packaging/make_bundle.sh        # -> dist/iotrace-<version>-bundle.tar.gz (~120 MB)
```

The bundle carries wheels for Python 3.9–3.12 on Linux x86_64 plus Prometheus, so the
cluster needs no internet. Copy it to each node and unpack: `tar xzf iotrace-*-bundle.tar.gz && cd iotrace-<version>`.
(Running `install.sh` from a plain source checkout also works, but then it downloads from PyPI/GitHub.)

**2. Try it with fake data on one node:**

```bash
sudo bash install.sh demo
```

**3. Real data:** a collector on every Lustre MDS and OSS, one server on an admin/login node:

```bash
sudo bash install.sh collector                                   # on mds1, oss1, oss2, ...
sudo bash install.sh server --collectors mds1:9105,oss1:9105,oss2:9105   # on the admin node
```

| role | runs | as | listens |
|---|---|---|---|
| `collector` | `iotrace-collector` (reads `lctl get_param *.job_stats`) | root (lctl needs it) | 0.0.0.0:9105 |
| `server` | `iotrace-prometheus` (15 days of history) | iotrace | 127.0.0.1:9095 |
| `server` | `iotrace-api` + dashboard | iotrace | 0.0.0.0:8095 |
| `demo` | all three, simulated collector | iotrace | collector on 127.0.0.1 |

Storage servers rarely have a Slurm client, so collectors there report jobs as
`unknown`; the server fills in user/account/partition with `squeue`/`sacct` on the
admin node. Lustre jobstats must already be on (`lctl get_param jobid_var` →
`SLURM_JOB_ID`); the collector installer warns if they are off but does not change it.

Useful options: `--api-port`, `--port`, `--prom-port`, `--prefix` (default `/opt/iotrace`),
`--python`, `--prometheus-url URL` (use the site's Prometheus; the installer prints the
scrape job to add), `--no-prometheus` (API reads collectors directly, 6 h history),
`--no-systemd`. Without root it installs to `~/iotrace` with no services.

**Day to day:**

```bash
/opt/iotrace/bin/iotrace-ctl status|restart|logs
sudo vi /etc/iotrace/iotrace.env        # ports, SMTP/webhook alerts, owner emails
sudo vi /etc/iotrace/prometheus.yml     # add or remove collectors
sudo bash /opt/iotrace/install.sh uninstall [--purge]
```

If firewalld is running, open the dashboard port (8095) and, on storage servers, 9105
for the admin node only; the installer prints the command but does not run it.

## Quick start (development)

### No Docker, no Prometheus (laptop or any Linux box, no root)

```bash
./run_local.sh start          # creates .venv, starts simulated collector + API
# open http://127.0.0.1:8080
./run_local.sh status
./run_local.sh stop
```

`API_HOST=0.0.0.0 ./run_local.sh start` makes the dashboard reachable from other machines.
In this mode the API scrapes the collector itself and keeps 6 h of history in memory.

### Docker Compose (collector + Prometheus + API)

```bash
docker compose up --build
# dashboard  http://localhost:8080
# prometheus http://localhost:9090
```

### By hand

```bash
python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
iotrace-collector --simulate --jobs 30          # :9105/metrics
iotrace-api --port 8080                         # reads the collector directly
IOTRACE_PROMETHEUS_URL=http://localhost:9090 iotrace-api   # or via Prometheus
pytest
```

## Collector

`iotrace-collector` polls `lctl get_param mdt.*.job_stats obdfilter.*.job_stats`,
sums each job across targets, resolves Slurm ids with `squeue` (falling back to
`sacct` for finished jobs, cached 60 s), and exports Prometheus counters:

| metric | meaning |
|---|---|
| `iotrace_job_read_bytes_total`, `iotrace_job_write_bytes_total` | bytes; `rate()` = bandwidth |
| `iotrace_job_read_ops_total`, `iotrace_job_write_ops_total` | data RPCs; `rate()` = IOPS |
| `iotrace_job_metadata_ops_total{op=...}` | open, close, stat (getattr), mkdir, unlink, rename, ... |
| `iotrace_job_info{state=...}` | Slurm metadata |
| `iotrace_collector_up`, `iotrace_collector_poll_seconds`, `iotrace_active_jobs` | collector health |

Every job series carries `job_id, user, account, partition, job_name, fs` labels.

`--simulate` renders real `lctl` text from a rolling population of fake jobs
(checkpointers, small-file storms, stat floods, tiny-I/O loggers, bandwidth hogs and
ordinary jobs), so it exercises the same parser and code path as a live cluster.

**Read-only by design:** the collector only ever runs `lctl get_param`, `squeue`
and `sacct`. It never sets Lustre or Slurm parameters. Lustre jobstats must already
be enabled by the admin (`jobid_var`), which IOTrace does not change.

On a real MDS/OSS, `lctl get_param` usually needs root, so run the collector as a
service there. The API and dashboard need no privileges.

## Dashboard and login

The dashboard has four tabs: **Overview** (cluster throughput with 1 h–7 d ranges and
hover values, top offenders, alerts by type), **Jobs** (search, filters, sortable
columns, CSV export, and a detail panel per job with history charts), **Alerts**
(filters, acknowledge/snooze, a ready-to-send message for the job owner) and
**Reports** (usage by user or account over 1/7/30 days, CSV export). Links such as
`/#/jobs/4211873` can be shared.

Everyone signs in. **Admins** see the whole cluster and can acknowledge alerts;
**users** see only their own jobs, alerts and usage (`IOTRACE_USER_SCOPE=all` lets
them see everything).

- **Local accounts** live in `users.json` (PBKDF2-hashed passwords). Manage them with
  `iotrace-ctl users list | add NAME [--admin] | passwd NAME | role NAME admin|user | del NAME`
  (or `iotrace-users --file users.json ...`). Changes apply at once; deleting a user or
  changing their password signs them out. The installer creates `admin` with a random
  password in `/etc/iotrace/initial-admin-password`.
- **Cluster (LDAP) accounts:** set `IOTRACE_AUTH=ldap`, `IOTRACE_LDAP_URL`,
  `IOTRACE_LDAP_USER_DN` (e.g. `uid={username},ou=People,dc=example,dc=edu`) and
  optionally `IOTRACE_LDAP_START_TLS=true`. Admins are members of
  `IOTRACE_LDAP_ADMIN_GROUP` or listed in `IOTRACE_ADMIN_USERS`. Local accounts keep
  working, so a local admin can still sign in if LDAP is down.
- Sessions are HMAC-signed HttpOnly cookies (`IOTRACE_SECRET_KEY`, 12 h by default);
  set `IOTRACE_COOKIE_SECURE=true` behind HTTPS. Five failed sign-ins lock that username
  and address for 15 minutes. The page sends a strict Content-Security-Policy and every
  state-changing request needs an `X-IOTrace: 1` header (CSRF protection).
- `IOTRACE_AUTH=none` turns login off (development only; also enables `/docs`).

## API

All endpoints except `/health` and `/auth/login` need a signed-in session.

| endpoint | returns |
|---|---|
| `POST /auth/login`, `POST /auth/logout`, `GET /auth/me` | sign in / out, current user |
| `GET /top-jobs?limit=20&sort=impact` | current per-job rates, impact score and rule flags; `sort` = impact, bandwidth, read, write, iops, metadata |
| `GET /job/{id}?range_s=1800&step_s=30` | current rates, findings and time series for one job |
| `GET /timeline?range_s=3600` | whole file system read/write/IOPS/metadata over time |
| `GET /alerts?severity=critical` | open and acknowledged findings with explanation and fix |
| `POST /alerts/ack`, `POST /alerts/unack` | admin: snooze an alert (job, rule, hours, note) |
| `GET /report/weekly?days=7` | bytes/ops totals by user, account and top jobs |
| `GET /health` | `{"status"}` anonymously; data source and per-collector status when signed in |

## Detection rules

| rule | fires when (defaults) | tells the user |
|---|---|---|
| Small-file storm | ≥ 200 opens+creates/s and avg I/O ≤ 128 KiB | pack into HDF5/tar, use node-local scratch |
| Metadata flood | ≥ 2000 metadata ops/s | stop polling/stat loops, `lfs find`, containerised Python |
| Tiny I/O requests | ≥ 500 IOPS and avg I/O < 64 KiB | buffer, ≥ 1 MiB transfers, collective MPI-IO |
| Sustained bandwidth hog | ≥ 2 GiB/s now and averaged over 5 min | checkpoint less, stage inputs, wider striping |

A finding is *critical* at 4× its threshold. All thresholds are in `config.example.yaml`.

## Configuration and notifications

Settings come from `IOTRACE_*` env vars or a YAML file named by `IOTRACE_CONFIG`
(see `config.example.yaml`); thresholds use `IOTRACE_T_*`. No credentials in code.

- `IOTRACE_NOTIFY_CHANNEL=log|webhook|smtp`, plus `IOTRACE_NOTIFY_WEBHOOK_URL` or
  `IOTRACE_SMTP_HOST / _USER / _PASSWORD`, `IOTRACE_ADMIN_EMAILS`.
- `IOTRACE_NOTIFY_OWNERS=true` and `IOTRACE_USER_EMAIL_DOMAIN=example.edu` send the job
  owner a friendly email with the fix suggestion.
- Each (job, rule) is notified at most once every 6 hours.

## Layout

```
iotrace/collector/   lustre.py (parser, lctl reader), slurm.py, simulate.py, metrics.py
iotrace/api/         main.py (FastAPI), sources.py (Prometheus or direct scrape)
iotrace/rules.py     detection rules and explanations
iotrace/notify.py    admin / owner notifications
iotrace/auth.py      login: password hashing, users file, LDAP, sessions, lockout
iotrace/users_cli.py iotrace-users account management
iotrace/dashboard/   login page and single-page dashboard (no external assets, strict CSP)
install.sh           cluster installer (demo / collector / server / uninstall)
packaging/           make_bundle.sh (offline bundle), fetch_wheels.py
tests/               pytest suite
```

## Roadmap (not MVP)

GPFS / BeeGFS / Ceph collectors; LLM assistant explaining a job's I/O; weekly
per-department reports and chargeback; community edition + per-server / per-PB license.

## License

IOTrace is free software under the [GNU Affero General Public License v3.0](LICENSE)
(AGPL-3.0-only). You can use, study, modify and share it; if you run a modified
version as a network service, you must offer its source to that service's users.

A commercial license, for using IOTrace without the AGPL's obligations (for example
inside a proprietary product), is available from the maintainer.
