"""Settings come from environment variables (IOTRACE_*) and an optional YAML file.

Precedence: env var > YAML file (IOTRACE_CONFIG) > default. No secrets live in code;
SMTP passwords and webhook URLs are only ever read from the environment or the file.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path

import yaml


@dataclass
class Thresholds:
    # Small-file storm: lots of opens/creates while each I/O is small.
    small_file_open_rate: float = 200.0          # opens+creates per second
    small_file_max_avg_io: float = 128 * 1024    # bytes
    # Metadata flood: stat/open/close/... rate hammering the MDS.
    metadata_ops_rate: float = 2000.0            # metadata ops per second
    # Low average I/O size with real volume behind it.
    low_io_min_iops: float = 500.0               # read+write ops per second
    low_io_max_avg_io: float = 64 * 1024         # bytes
    # Sustained bandwidth hog.
    bandwidth_bytes_rate: float = 2 * 1024**3    # bytes per second
    bandwidth_sustain_s: int = 300               # must hold for this long (seconds)
    # A rule fires "critical" when the measured value reaches this multiple of the threshold.
    critical_factor: float = 4.0


@dataclass
class Settings:
    # Where the API reads metrics from: Prometheus if set, otherwise scrape the collector directly.
    prometheus_url: str = ""
    collector_url: str = "http://127.0.0.1:9105/metrics"   # comma separated for several
    # Fill in user/account/partition on the API host when collectors could not
    # (storage servers usually have no Slurm client). auto | off
    slurm_lookup: str = "auto"
    rate_window_s: int = 60
    direct_retention_s: int = 6 * 3600

    # Notifications. "log" just logs; "webhook" posts JSON; "smtp" sends email.
    notify_channel: str = "log"
    notify_interval_s: int = 60
    notify_webhook_url: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "iotrace@localhost"
    admin_emails: str = ""                       # comma separated
    notify_owners: bool = False                  # friendly email to job owner
    user_email_domain: str = ""                  # user@<domain> for owner emails

    # Login. "local" = accounts in users_file; "ldap" = LDAP bind, plus local accounts
    # (so a local admin still works if LDAP is down); "none" = no login (development only).
    auth: str = "local"
    users_file: str = "users.json"
    secret_key: str = ""                         # signs session cookies; random per start if empty
    session_hours: float = 12.0
    cookie_secure: bool = False                  # set true when served over HTTPS
    user_scope: str = "own"                      # what non-admins see: "own" jobs or "all"
    admin_users: str = ""                        # comma separated; LDAP users who are admins
    state_dir: str = ""                          # where alert acknowledgements are kept
    ldap_url: str = ""                           # ldap://ldap.example.edu or ldaps://...
    ldap_user_dn: str = "uid={username},ou=People,dc=example,dc=edu"
    ldap_start_tls: bool = False
    ldap_admin_group: str = ""                   # group DN whose members are admins

    thresholds: Thresholds = field(default_factory=Thresholds)


def _coerce(value: str, typ):
    if typ is bool or typ == "bool":
        return str(value).strip().lower() in {"1", "true", "yes", "on"}
    if typ is int or typ == "int":
        return int(value)
    if typ is float or typ == "float":
        return float(value)
    return value


def _apply(obj, data: dict, env_prefix: str) -> None:
    for f in fields(obj):
        if f.name == "thresholds":
            continue
        if f.name in data:
            setattr(obj, f.name, _coerce(data[f.name], f.type))
        env = os.environ.get(f"{env_prefix}{f.name.upper()}")
        if env is not None:
            setattr(obj, f.name, _coerce(env, f.type))


def load_settings(path: str | None = None) -> Settings:
    path = path or os.environ.get("IOTRACE_CONFIG")
    data: dict = {}
    if path and Path(path).exists():
        data = yaml.safe_load(Path(path).read_text()) or {}
    s = Settings()
    _apply(s, data, "IOTRACE_")
    _apply(s.thresholds, data.get("thresholds", {}) or {}, "IOTRACE_T_")
    return s
