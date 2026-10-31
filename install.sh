#!/usr/bin/env bash
# IOTrace installer.
#
#   sudo bash install.sh demo                         # simulated data, everything on this host
#   sudo bash install.sh collector --fs scratch       # on each Lustre MDS / OSS
#   sudo bash install.sh server --collectors mds1:9105,oss1:9105,oss2:9105
#   sudo bash install.sh uninstall [--purge]
#
# Run from an unpacked source tree or offline bundle (bundles carry wheels/ and vendor/,
# so no internet is needed). Without root it installs to ~/iotrace with no services;
# start/stop it with ~/iotrace/bin/iotrace-ctl.
#
# The installer never changes Lustre, Slurm, firewall or SELinux settings.

set -euo pipefail

SRC_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PROM_VERSION=${PROM_VERSION:-2.53.0}
MARKER=.iotrace-install

ROLE=""; PREFIX=""; PYTHON=""; FS=""; SIMULATE=0
COLLECTOR_PORT=9105; COLLECTOR_HOST=""; API_HOST=0.0.0.0; API_PORT=8095; PROM_PORT=9095
COLLECTORS=""; PROM_URL=""; NO_PROM=0; NO_SYSTEMD=0; NO_START=0; PURGE=0

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARNING:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
  cat <<'EOF'

Options:
  --prefix DIR           install directory (default /opt/iotrace, or ~/iotrace without root)
  --python PATH          Python >= 3.9 to use (default: newest found)
  --fs NAME              collector: file system label (default: detected from lctl)
  --simulate             collector: generate fake data instead of reading lctl
  --port N               collector port (default 9105)
  --collectors LIST      server: comma separated host:port of every collector
  --api-host ADDR        dashboard listen address (default 0.0.0.0)
  --api-port N           dashboard port (default 8095)
  --prom-port N          bundled Prometheus port, localhost only (default 9095)
  --prometheus-url URL   server: use an existing Prometheus instead of installing one
  --no-prometheus        server: read collectors directly (small sites, 6 h history)
  --no-systemd           do not install services; use <prefix>/bin/iotrace-ctl
  --no-start             install but do not start
  --purge                uninstall: also remove config, data and the iotrace user
EOF
  exit "${1:-0}"
}

# ---------------------------------------------------------------- arguments
[ $# -ge 1 ] || usage 1
ROLE=$1; shift
case $ROLE in demo|collector|server|uninstall) ;; -h|--help) usage 0 ;; *) usage 1 ;; esac
while [ $# -gt 0 ]; do
  case $1 in
    --prefix) PREFIX=$2; shift ;;
    --python) PYTHON=$2; shift ;;
    --fs) FS=$2; shift ;;
    --simulate) SIMULATE=1 ;;
    --port) COLLECTOR_PORT=$2; shift ;;
    --collectors) COLLECTORS=$2; shift ;;
    --api-host) API_HOST=$2; shift ;;
    --api-port) API_PORT=$2; shift ;;
    --prom-port) PROM_PORT=$2; shift ;;
    --prometheus-url) PROM_URL=$2; shift ;;
    --no-prometheus) NO_PROM=1 ;;
    --no-systemd) NO_SYSTEMD=1 ;;
    --no-start) NO_START=1 ;;
    --purge) PURGE=1 ;;
    -h|--help) usage 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
  shift
done

IS_ROOT=0; [ "$(id -u)" -eq 0 ] && IS_ROOT=1
if [ $IS_ROOT -eq 0 ] || ! command -v systemctl >/dev/null 2>&1; then
  [ $NO_SYSTEMD -eq 1 ] || [ "$ROLE" = uninstall ] || say "not root (or no systemd): installing without services"
  NO_SYSTEMD=1
fi
PREFIX=${PREFIX:-$([ $IS_ROOT -eq 1 ] && echo /opt/iotrace || echo "$HOME/iotrace")}
if [ $NO_SYSTEMD -eq 1 ]; then
  CONF_DIR=$PREFIX/etc; PROM_DATA=$PREFIX/data/prometheus
else
  CONF_DIR=/etc/iotrace; PROM_DATA=/var/lib/iotrace-prometheus
fi
UNIT_DIR=/etc/systemd/system
UNITS="iotrace-collector iotrace-prometheus iotrace-api"

# ---------------------------------------------------------------- uninstall
uninstall() {
  # The manifest says how it was installed: <prefix>/etc (no systemd) or /etc/iotrace.
  local conf="" c
  for c in "$PREFIX/etc" /etc/iotrace; do
    if [ -f "$c/install.env" ]; then conf=$c; break; fi
  done
  if [ -n "$conf" ]; then
    # shellcheck disable=SC1091
    . "$conf/install.env"
  else
    conf=$CONF_DIR
  fi
  if [ "${MODE:-}" = systemd ]; then
    for u in $UNITS; do
      systemctl disable --now "$u" >/dev/null 2>&1 || true
      rm -f "$UNIT_DIR/$u.service"
    done
    systemctl daemon-reload
  elif [ -x "$PREFIX/bin/iotrace-ctl" ]; then
    "$PREFIX/bin/iotrace-ctl" stop || true
  fi
  if [ -d "$PREFIX" ]; then
    [ -f "$PREFIX/$MARKER" ] || die "$PREFIX was not created by this installer; not removing it"
    rm -rf "$PREFIX"
    say "removed $PREFIX"
  fi
  if [ $PURGE -eq 1 ]; then
    rm -rf "$conf" "${PROM_DATA_DIR:-$PROM_DATA}" ${STATE_DIR_PATH:+"$STATE_DIR_PATH"}
    if [ "${CREATED_USER:-0}" = 1 ] && id iotrace >/dev/null 2>&1; then userdel iotrace || true; fi
    say "removed config ($conf) and data"
  else
    if [ -d "$conf" ]; then say "kept config in $conf (use --purge to remove)"; fi
  fi
  say "IOTrace uninstalled"
  return 0
}
[ "$ROLE" = uninstall ] && { uninstall; exit 0; }

# ---------------------------------------------------------------- role setup
WANT_COLLECTOR=0; WANT_PROM=0; WANT_API=0
case $ROLE in
  demo)
    SIMULATE=1; WANT_COLLECTOR=1; WANT_API=1
    COLLECTOR_HOST=127.0.0.1
    COLLECTORS=${COLLECTORS:-127.0.0.1:$COLLECTOR_PORT} ;;
  collector)
    WANT_COLLECTOR=1
    COLLECTOR_HOST=0.0.0.0 ;;
  server)
    WANT_API=1
    [ -n "$COLLECTORS" ] || [ -n "$PROM_URL" ] || die "server needs --collectors host:port,... (or --prometheus-url)" ;;
esac
if [ $WANT_API -eq 1 ] && [ -z "$PROM_URL" ] && [ $NO_PROM -eq 0 ]; then WANT_PROM=1; fi

ARCH=$(uname -m)
case $ARCH in x86_64) PARCH=amd64 ;; aarch64) PARCH=arm64 ;; *) PARCH=$ARCH ;; esac

# ---------------------------------------------------------------- checks
find_python() {
  local c
  for c in ${PYTHON:-python3.13 python3.12 python3.11 python3.10 python3.9 python3}; do
    command -v "$c" >/dev/null 2>&1 || continue
    if "$c" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
      command -v "$c"; return 0
    fi
  done
  return 1
}
PY=$(find_python) || die "need Python >= 3.9 (found: $(python3 --version 2>&1 || echo none)).
  RHEL/Rocky 8: dnf install python39   Ubuntu: apt install python3 python3-venv
  or pass --python /path/to/python3.x"
"$PY" -c 'import venv, ensurepip' 2>/dev/null || die "$PY has no venv/ensurepip module (Debian/Ubuntu: apt install python3-venv)"

port_busy() {
  if command -v ss >/dev/null 2>&1; then ss -ltn 2>/dev/null | awk '{print $4}' | grep -Eq "[:.]$1\$"
  else (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; fi
}

if [ $WANT_COLLECTOR -eq 1 ] && [ $SIMULATE -eq 0 ]; then
  command -v lctl >/dev/null 2>&1 || die "lctl not found: this does not look like a Lustre server.
  Run 'collector' on each MDS/OSS, or try 'demo' (or --simulate) for fake data."
  [ $IS_ROOT -eq 1 ] || warn "lctl get_param usually needs root; the collector may see no jobs"
  targets=$(lctl get_param -N 'mdt.*.job_stats' 'obdfilter.*.job_stats' 2>/dev/null || true)
  [ -n "$targets" ] || warn "no mdt/obdfilter job_stats on this node; is it an MDS or OSS?"
  jv=$(lctl get_param -n jobid_var 2>/dev/null || echo unknown)
  if [ "$jv" = disable ]; then
    warn "Lustre jobstats are disabled (jobid_var=disable). IOTrace will not change this;
  an admin enables it with: lctl set_param -P jobid_var=SLURM_JOB_ID  (on the MGS)"
  fi
  if [ -z "$FS" ]; then
    FS=$(printf '%s\n' "$targets" | sed -n 's/^[a-z]*\.\([A-Za-z0-9_]*\)-[A-Z]*[0-9a-fA-F]*\..*/\1/p' | head -1)
  fi
fi
FS=${FS:-$([ $SIMULATE -eq 1 ] && echo scratch || echo lustre)}

# ---------------------------------------------------------------- stop a previous install
if [ $NO_SYSTEMD -eq 0 ]; then
  for u in $UNITS; do systemctl stop "$u" >/dev/null 2>&1 || true; done
elif [ -x "$PREFIX/bin/iotrace-ctl" ]; then
  "$PREFIX/bin/iotrace-ctl" stop >/dev/null 2>&1 || true
fi
if [ -d "$PREFIX" ] && [ ! -f "$PREFIX/$MARKER" ] && [ -n "$(ls -A "$PREFIX" 2>/dev/null)" ]; then
  die "$PREFIX exists and was not created by this installer; choose another --prefix"
fi

busy=""
[ $WANT_COLLECTOR -eq 1 ] && port_busy "$COLLECTOR_PORT" && busy="$busy collector:$COLLECTOR_PORT(--port)"
[ $WANT_PROM -eq 1 ] && port_busy "$PROM_PORT" && busy="$busy prometheus:$PROM_PORT(--prom-port)"
[ $WANT_API -eq 1 ] && port_busy "$API_PORT" && busy="$busy dashboard:$API_PORT(--api-port)"
[ -z "$busy" ] || die "port(s) already in use:$busy. Pick free ones with the options shown."

# ---------------------------------------------------------------- install python app
say "installing IOTrace to $PREFIX using $PY ($("$PY" --version 2>&1))"
mkdir -p "$PREFIX/bin" "$PREFIX/logs" "$PREFIX/run" "$CONF_DIR"
touch "$PREFIX/$MARKER"
rm -rf "$PREFIX/.venv"
"$PY" -m venv "$PREFIX/.venv"
PIP="$PREFIX/.venv/bin/python -m pip --disable-pip-version-check -q"
if [ -d "$SRC_DIR/wheels" ]; then
  pyver=$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
  wheels=$SRC_DIR/wheels/py$pyver
  [ -d "$wheels" ] || die "this bundle has no wheels for Python $pyver (has: $(ls "$SRC_DIR/wheels" | tr '\n' ' ')).
  Pass --python with one of those versions, or rebuild with PY_VERSIONS=$pyver packaging/make_bundle.sh"
  say "offline install from bundled wheels (Python $pyver)"
  $PIP install --no-index --find-links "$wheels" iotrace \
    || die "bundled wheels do not fit this machine ($(uname -m)). Rebuild the bundle with ARCHES=$(uname -m)."
else
  say "online install from PyPI"
  $PIP install --upgrade pip >/dev/null 2>&1 || true
  $PIP install "$SRC_DIR" || die "pip install failed (no internet? use an offline bundle: packaging/make_bundle.sh)"
fi
cp "$SRC_DIR/config.example.yaml" "$CONF_DIR/config.example.yaml" 2>/dev/null || true
# Keep a copy so `<prefix>/install.sh uninstall` works after the bundle is deleted.
[ "$SRC_DIR" = "$PREFIX" ] || cp "$SRC_DIR/install.sh" "$PREFIX/install.sh"

# ---------------------------------------------------------------- prometheus
if [ $WANT_PROM -eq 1 ]; then
  tarball=$(ls "$SRC_DIR"/vendor/prometheus-*.linux-"$PARCH".tar.gz 2>/dev/null | head -1 || true)
  if [ -z "$tarball" ]; then
    say "downloading Prometheus $PROM_VERSION ($PARCH)"
    tmp=$(mktemp -d)
    base=https://github.com/prometheus/prometheus/releases/download/v$PROM_VERSION
    name=prometheus-$PROM_VERSION.linux-$PARCH.tar.gz
    curl -fsSL -o "$tmp/$name" "$base/$name" && curl -fsSL -o "$tmp/sha256sums.txt" "$base/sha256sums.txt" \
      || die "cannot download Prometheus (no internet?). Use an offline bundle or --no-prometheus."
    (cd "$tmp" && grep " $name\$" sha256sums.txt | sha256sum -c --quiet -) || die "Prometheus checksum mismatch"
    tarball=$tmp/$name
  fi
  rm -rf "$PREFIX/prometheus" && mkdir -p "$PREFIX/prometheus"
  tar xzf "$tarball" -C "$PREFIX/prometheus" --strip-components=1
  [ -n "${tmp:-}" ] && rm -rf "$tmp"
  targets=$(printf '%s' "$COLLECTORS" | tr ',' '\n' | sed '/^ *$/d; s/^ *//; s/ *$//; s/.*/"&"/' | paste -sd, -)
  cat > "$CONF_DIR/prometheus.yml" <<EOF
# Written by install.sh. Add or remove collectors here, then restart iotrace-prometheus.
global:
  scrape_interval: 15s
scrape_configs:
  - job_name: iotrace
    static_configs:
      - targets: [$targets]
EOF
  PROM_URL=http://127.0.0.1:$PROM_PORT
fi

# ---------------------------------------------------------------- settings file
ENV_FILE=$CONF_DIR/iotrace.env
USERS_FILE=$CONF_DIR/users.json
if [ $NO_SYSTEMD -eq 0 ]; then STATE_DIR=/var/lib/iotrace; else STATE_DIR=$PREFIX/data/state; fi
# Settings the admin added (SMTP, LDAP, the session key, ...) survive a reinstall;
# only the lines this installer manages are rewritten.
KEEP=""
if [ -f "$ENV_FILE" ]; then
  cp "$ENV_FILE" "$ENV_FILE.bak-$(date +%Y%m%d%H%M%S)"
  KEEP=$(grep -E '^IOTRACE_[A-Z_]+=' "$ENV_FILE" \
    | grep -vE '^IOTRACE_(PROMETHEUS_URL|COLLECTOR_URL|USERS_FILE|STATE_DIR)=' || true)
  say "kept your settings; previous file saved as $ENV_FILE.bak-*"
fi
kept() { printf '%s\n' "$KEEP" | grep -q "^$1="; }
default() { kept "$1" || echo "$1=$2"; }
collector_args="--fs $FS --host ${COLLECTOR_HOST:-0.0.0.0} --port $COLLECTOR_PORT"
[ $SIMULATE -eq 1 ] && collector_args="--simulate $collector_args"
{
  echo "# IOTrace settings (written by install.sh). Restart the services after editing."
  echo "# All IOTRACE_* options are listed in config.example.yaml next to this file."
  echo "COLLECTOR_ARGS=\"$collector_args\""
  echo "API_HOST=$API_HOST"
  echo "API_PORT=$API_PORT"
  echo "PROM_PORT=$PROM_PORT"
  if [ -n "$PROM_URL" ]; then echo "IOTRACE_PROMETHEUS_URL=$PROM_URL"
  else echo "IOTRACE_COLLECTOR_URL=$COLLECTORS"; fi
  echo "IOTRACE_USERS_FILE=$USERS_FILE"
  echo "IOTRACE_STATE_DIR=$STATE_DIR"
  [ -n "$KEEP" ] && printf '%s\n' "$KEEP"
  default IOTRACE_AUTH local
  # Signs login cookies; keep it secret. Changing it signs everyone out.
  default IOTRACE_SECRET_KEY "$("$PY" -c 'import secrets; print(secrets.token_urlsafe(32))')"
  default IOTRACE_USER_SCOPE own
  default IOTRACE_NOTIFY_CHANNEL log
  echo "# --- login with cluster (LDAP) accounts: set IOTRACE_AUTH=ldap and:"
  echo "# IOTRACE_LDAP_URL=ldap://ldap.example.edu"
  echo "# IOTRACE_LDAP_USER_DN=uid={username},ou=People,dc=example,dc=edu"
  echo "# IOTRACE_LDAP_START_TLS=true"
  echo "# IOTRACE_LDAP_ADMIN_GROUP=cn=hpcadmins,ou=Group,dc=example,dc=edu"
  echo "# IOTRACE_ADMIN_USERS=alice,bob"
  echo "# IOTRACE_COOKIE_SECURE=true          # when served over HTTPS"
  echo "# --- notifications:"
  echo "# IOTRACE_NOTIFY_CHANNEL=smtp"
  echo "# IOTRACE_SMTP_HOST=smtp.example.edu"
  echo "# IOTRACE_SMTP_USER="
  echo "# IOTRACE_SMTP_PASSWORD="
  echo "# IOTRACE_ADMIN_EMAILS=hpc-admins@example.edu"
  echo "# IOTRACE_NOTIFY_OWNERS=true"
  echo "# IOTRACE_USER_EMAIL_DOMAIN=example.edu"
} > "$ENV_FILE"
chmod 640 "$ENV_FILE"
chmod 600 "$ENV_FILE".bak-* 2>/dev/null || true   # backups hold the session key too
mkdir -p "$STATE_DIR"

# First admin account, if there is none yet. The password goes to a root-only file,
# never to the terminal or logs.
if [ $WANT_API -eq 1 ] && [ ! -s "$USERS_FILE" ]; then
  "$PREFIX/.venv/bin/iotrace-users" --file "$USERS_FILE" add admin --admin \
    --generate-to "$CONF_DIR/initial-admin-password" >/dev/null
  FIRST_ADMIN=1
fi

COMPONENTS=""
[ $WANT_COLLECTOR -eq 1 ] && COMPONENTS="$COMPONENTS collector"
[ $WANT_PROM -eq 1 ] && COMPONENTS="$COMPONENTS prometheus"
[ $WANT_API -eq 1 ] && COMPONENTS="$COMPONENTS api"

CMD_COLLECTOR="$PREFIX/.venv/bin/iotrace-collector"
CMD_API="$PREFIX/.venv/bin/iotrace-api"
CMD_PROM="$PREFIX/prometheus/prometheus"

# ---------------------------------------------------------------- services
# Remember across re-installs whether we created the iotrace user (so --purge removes only ours).
CREATED_USER=0
grep -qs '^CREATED_USER=1' "$CONF_DIR/install.env" && CREATED_USER=1
if [ $NO_SYSTEMD -eq 0 ]; then
  if ! id iotrace >/dev/null 2>&1; then
    useradd --system --no-create-home --home-dir /nonexistent --shell /sbin/nologin iotrace
    CREATED_USER=1
  fi
  chgrp iotrace "$ENV_FILE"
  if [ -f "$USERS_FILE" ]; then chgrp iotrace "$USERS_FILE"; chmod 640 "$USERS_FILE"; fi
  harden="NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictRealtime=yes
RestrictNamespaces=yes
LockPersonality=yes
SystemCallArchitectures=native"
  # API and Prometheus run unprivileged: no capabilities, no devices. AF_UNIX stays for
  # squeue/sacct (munge, nslcd sockets). Not applied to the root collector, which
  # needs lctl's access to /dev/obd and /proc/fs/lustre on real servers.
  harden_unpriv="$harden
CapabilityBoundingSet=
AmbientCapabilities=
PrivateDevices=yes
ProtectKernelTunables=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
UMask=0027"
  # Reading jobstats with lctl needs root; simulated data does not.
  collector_user=$([ $SIMULATE -eq 1 ] && echo iotrace || echo root)
  collector_harden=$([ $SIMULATE -eq 1 ] && echo "$harden_unpriv" || echo "$harden")
  if [ $WANT_COLLECTOR -eq 1 ]; then
    cat > "$UNIT_DIR/iotrace-collector.service" <<EOF
[Unit]
Description=IOTrace collector (read-only Lustre jobstats -> Prometheus metrics)
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=$ENV_FILE
ExecStart=$CMD_COLLECTOR \$COLLECTOR_ARGS
User=$collector_user
Restart=on-failure
RestartSec=5
$collector_harden

[Install]
WantedBy=multi-user.target
EOF
  fi
  if [ $WANT_PROM -eq 1 ]; then
    cat > "$UNIT_DIR/iotrace-prometheus.service" <<EOF
[Unit]
Description=IOTrace Prometheus (metrics history)
After=network-online.target

[Service]
EnvironmentFile=$ENV_FILE
ExecStart=$CMD_PROM --config.file=$CONF_DIR/prometheus.yml --storage.tsdb.path=$PROM_DATA --storage.tsdb.retention.time=15d --web.listen-address=127.0.0.1:\${PROM_PORT}
User=iotrace
StateDirectory=iotrace-prometheus
Restart=on-failure
RestartSec=5
$harden_unpriv

[Install]
WantedBy=multi-user.target
EOF
  fi
  if [ $WANT_API -eq 1 ]; then
    cat > "$UNIT_DIR/iotrace-api.service" <<EOF
[Unit]
Description=IOTrace API and dashboard
After=network-online.target iotrace-prometheus.service iotrace-collector.service

[Service]
EnvironmentFile=$ENV_FILE
ExecStart=$CMD_API --host \${API_HOST} --port \${API_PORT}
User=iotrace
StateDirectory=iotrace
Restart=on-failure
RestartSec=5
$harden_unpriv

[Install]
WantedBy=multi-user.target
EOF
  fi
  systemctl daemon-reload
fi

# iotrace-ctl: start/stop/status for either mode.
cat > "$PREFIX/bin/iotrace-ctl" <<EOF
#!/usr/bin/env bash
# iotrace-ctl start|stop|restart|status|logs   (written by install.sh)
set -uo pipefail
MODE=$([ $NO_SYSTEMD -eq 0 ] && echo systemd || echo nohup)
PREFIX=$PREFIX
COMPONENTS="$COMPONENTS"
set -a; . "$ENV_FILE"; set +a
cmd_for() {
  case \$1 in
    collector)  echo "$CMD_COLLECTOR \$COLLECTOR_ARGS" ;;
    prometheus) echo "$CMD_PROM --config.file=$CONF_DIR/prometheus.yml --storage.tsdb.path=$PROM_DATA --storage.tsdb.retention.time=15d --web.listen-address=127.0.0.1:\$PROM_PORT" ;;
    api)        echo "$CMD_API --host \$API_HOST --port \$API_PORT" ;;
  esac
}
running() { [ -f "\$PREFIX/run/\$1.pid" ] && kill -0 "\$(cat "\$PREFIX/run/\$1.pid")" 2>/dev/null; }
case \${1:-status} in
  start|stop|restart|status)
    if [ "\$MODE" = systemd ]; then
      extra=""; [ "\$1" = status ] && extra="--lines=0"
      for c in \$COMPONENTS; do systemctl "\$1" "iotrace-\$c" --no-pager \$extra; done
      exit
    fi ;;
  logs)
    if [ "\$MODE" = systemd ]; then exec journalctl -n 50 --no-pager \$(for c in \$COMPONENTS; do printf -- '-u iotrace-%s ' "\$c"; done); fi
    exec tail -n 30 \$(for c in \$COMPONENTS; do printf '%s ' "\$PREFIX/logs/\$c.log"; done) ;;
  users)   # dashboard accounts: iotrace-ctl users list|add|passwd|role|del ...
    shift; exec "$PREFIX/.venv/bin/iotrace-users" --file "$USERS_FILE" "\$@" ;;
  *) echo "usage: iotrace-ctl start|stop|restart|status|logs|users"; exit 1 ;;
esac
case \$1 in
  stop|restart)
    for c in \$COMPONENTS; do
      if running "\$c"; then
        pid=\$(cat "\$PREFIX/run/\$c.pid"); kill "\$pid"
        # wait for it to release its port; force after 10 s
        for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "\$pid" 2>/dev/null || break; sleep 1; done
        kill -0 "\$pid" 2>/dev/null && kill -9 "\$pid"
        echo "stopped \$c"
      fi
      rm -f "\$PREFIX/run/\$c.pid"
    done
    [ "\$1" = stop ] && exit 0 ;;
esac
case \$1 in
  start|restart)
    mkdir -p "$PROM_DATA"
    for c in \$COMPONENTS; do
      running "\$c" && { echo "\$c already running"; continue; }
      # shellcheck disable=SC2046
      setsid nohup \$(cmd_for "\$c") > "\$PREFIX/logs/\$c.log" 2>&1 < /dev/null &
      echo \$! > "\$PREFIX/run/\$c.pid"; echo "started \$c (pid \$!)"
    done ;;
  status)
    for c in \$COMPONENTS; do
      if running "\$c"; then echo "\$c: running (pid \$(cat "\$PREFIX/run/\$c.pid"))"; else echo "\$c: stopped"; fi
    done ;;
esac
EOF
chmod 755 "$PREFIX/bin/iotrace-ctl"

cat > "$CONF_DIR/install.env" <<EOF
ROLE=$ROLE
MODE=$([ $NO_SYSTEMD -eq 0 ] && echo systemd || echo nohup)
PREFIX=$PREFIX
COMPONENTS="$COMPONENTS"
PROM_DATA_DIR=$PROM_DATA
STATE_DIR_PATH=$STATE_DIR
CREATED_USER=$CREATED_USER
EOF

# ---------------------------------------------------------------- start + check
if [ $NO_START -eq 1 ]; then
  say "installed; start with: $PREFIX/bin/iotrace-ctl start"
  exit 0
fi
if [ $NO_SYSTEMD -eq 0 ]; then
  for c in $COMPONENTS; do systemctl enable --now "iotrace-$c" >/dev/null 2>&1 || die "iotrace-$c failed to start: journalctl -u iotrace-$c"; done
else
  "$PREFIX/bin/iotrace-ctl" start
fi

check_url() {  # url, seconds
  "$PREFIX/.venv/bin/python" - "$1" "$2" <<'PY'
import sys, time, urllib.request
url, deadline = sys.argv[1], time.time() + float(sys.argv[2])
while time.time() < deadline:
    try:
        urllib.request.urlopen(url, timeout=3).read(); sys.exit(0)
    except Exception:
        time.sleep(1)
sys.exit(1)
PY
}
ok=1
if [ $WANT_COLLECTOR -eq 1 ]; then
  check_url "http://127.0.0.1:$COLLECTOR_PORT/metrics" 30 && say "collector is serving http://$([ "$COLLECTOR_HOST" = 127.0.0.1 ] && echo 127.0.0.1 || (hostname -f 2>/dev/null || hostname)):$COLLECTOR_PORT/metrics" \
    || { warn "collector did not answer; see: $PREFIX/bin/iotrace-ctl logs"; ok=0; }
fi
if [ $WANT_API -eq 1 ]; then
  if check_url "http://127.0.0.1:$API_PORT/health" 40; then
    host=$( [ "$API_HOST" = 0.0.0.0 ] && (hostname -I 2>/dev/null | awk '{print $1}') || echo "$API_HOST")
    say "dashboard: http://${host:-localhost}:$API_PORT/"
  else
    warn "dashboard did not answer; see: $PREFIX/bin/iotrace-ctl logs"; ok=0
  fi
fi

echo
say "settings:  $ENV_FILE"
say "control:   $PREFIX/bin/iotrace-ctl start|stop|restart|status|logs"
if [ $WANT_API -eq 1 ]; then
  say "accounts:  $PREFIX/bin/iotrace-ctl users list|add NAME [--admin]|passwd NAME|del NAME"
  if [ "${FIRST_ADMIN:-0}" = 1 ]; then
    say "first sign-in: user 'admin', password in $CONF_DIR/initial-admin-password"
    say "           change it after signing in (iotrace-ctl users passwd admin), then delete that file"
  fi
fi
if [ "$ROLE" = server ] && [ $WANT_PROM -eq 0 ] && [ $NO_PROM -eq 0 ]; then
  say "using existing Prometheus $PROM_URL: add this scrape job to its prometheus.yml:"
  printf '  - job_name: iotrace\n    static_configs:\n      - targets: [%s]\n' \
    "$(printf '%s' "$COLLECTORS" | tr ',' '\n' | sed '/^ *$/d; s/.*/"&"/' | paste -sd, -)"
fi
if [ $WANT_COLLECTOR -eq 1 ] && [ "$ROLE" = collector ]; then
  say "next: on the admin node run  install.sh server --collectors $(hostname -s):$COLLECTOR_PORT,<other servers>"
fi
if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active -q firewalld 2>/dev/null; then
  p=$([ "$ROLE" = collector ] && echo "$COLLECTOR_PORT" || echo "$API_PORT")
  warn "firewalld is active and was not changed. To allow access: firewall-cmd --permanent --add-port=$p/tcp && firewall-cmd --reload"
fi
[ $ok -eq 1 ] || exit 1
