# Changelog

## 0.2.0 — 2026-10-31

**Login and an interactive dashboard.**

- Sign-in for the dashboard and API. Local accounts (PBKDF2-hashed, managed with
  `iotrace-users` / `iotrace-ctl users`) and optional LDAP (cluster accounts, admin
  group). Signed HttpOnly session cookies, lockout after 5 failed attempts, CSRF
  header check, strict Content-Security-Policy.
- Roles: admins see the whole cluster; users see only their own jobs, alerts and usage
  (`IOTRACE_USER_SCOPE=all` to change).
- New dashboard with Overview / Jobs / Alerts / Reports tabs: file system throughput
  chart (1 h – 7 d, hover values), search and filters, sortable columns, paging, job
  detail panel with history charts, CSV export, shareable links.
- Alerts can be acknowledged (snoozed 4 h – 7 days, with a note) by admins; snoozed
  alerts are not notified. A ready-to-send message for the job owner on every alert.
- New endpoints: `/auth/login`, `/auth/logout`, `/auth/me`, `/timeline`,
  `/alerts/ack`, `/alerts/unack`. `/health` shows details only when signed in.
- Installer: creates the first `admin` account (password in a root-only file),
  generates a persistent session key, keeps admin-edited settings across reinstalls,
  adds `iotrace-ctl users`.
- Faster history queries in direct mode.

**Upgrading from 0.1.0:** after the upgrade the dashboard asks for a login. Sign in
as `admin` with the password in `/etc/iotrace/initial-admin-password`, then set your
own with `iotrace-ctl users passwd admin`.

## 0.1.0 — 2026-10-31

First prototype: Lustre jobstats collector with simulate mode, Slurm mapping,
Prometheus metrics, FastAPI backend, four detection rules with plain-language
explanations, dashboard, notifications, systemd installer and offline bundle.
