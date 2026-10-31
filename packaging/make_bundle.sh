#!/usr/bin/env bash
# Build an offline install bundle: source + Linux wheels + Prometheus.
#
#   bash packaging/make_bundle.sh            -> dist/iotrace-<ver>-bundle.tar.gz
#
# Run on any machine with internet (Linux, macOS or Git Bash on Windows). The bundle
# installs on clusters without internet access:
#   tar xzf iotrace-<ver>-bundle.tar.gz && cd iotrace-<ver> && sudo bash install.sh demo
#
# PY_VERSIONS, ARCHES and PROM_VERSION can be overridden from the environment.
set -euo pipefail
cd "$(dirname "$0")/.."

PY_VERSIONS=${PY_VERSIONS:-"3.9 3.10 3.11 3.12"}
ARCHES=${ARCHES:-"x86_64"}                  # add aarch64 for ARM clusters
PROM_VERSION=${PROM_VERSION:-2.53.0}
VER=$(sed -n 's/^version *= *"\(.*\)"/\1/p' pyproject.toml | head -1)

PY=${PYTHON:-}
if [ -z "$PY" ]; then
  for c in .venv/bin/python .venv/Scripts/python python3 python; do
    if command -v "$c" >/dev/null 2>&1 || [ -x "$c" ]; then PY=$c; break; fi
  done
fi
[ -n "$PY" ] || { echo "need python with pip" >&2; exit 1; }

OUT=dist/iotrace-$VER
rm -rf "$OUT" && mkdir -p "$OUT/wheels" "$OUT/vendor"
echo "==> source"
tar cf - --exclude=__pycache__ install.sh run_local.sh README.md pyproject.toml config.example.yaml \
  docker-compose.yml Dockerfile prometheus iotrace tests packaging | tar xf - -C "$OUT"

echo "==> iotrace wheel"
"$PY" -m pip wheel --disable-pip-version-check -q --no-deps -w "$OUT" .
WHEEL=$(ls "$OUT"/iotrace-*.whl)

# One complete, self-consistent set per Python version (wheels/py3.9, ...): old pips
# do not skip wheels whose Requires-Python does not match, so sets must not be mixed.
for v in $PY_VERSIONS; do
  dir=$OUT/wheels/py$v
  mkdir -p "$dir" && cp "$WHEEL" "$dir/"
  for arch in $ARCHES; do
    echo "==> wheels for Python $v / $arch"
    # manylinux2014 = glibc 2.17+, so RHEL/Rocky 7+, Ubuntu 18.04+, SLES 15.
    "$PY" packaging/fetch_wheels.py "$dir" "$v" "$arch" "$WHEEL"
  done
done
rm -f "$WHEEL"

for arch in $ARCHES; do
  parch=$([ "$arch" = x86_64 ] && echo amd64 || echo arm64)
  name=prometheus-$PROM_VERSION.linux-$parch.tar.gz
  base=https://github.com/prometheus/prometheus/releases/download/v$PROM_VERSION
  echo "==> $name"
  curl -fsSL -o "$OUT/vendor/$name" "$base/$name"
  curl -fsSL -o "$OUT/vendor/sha256sums.txt" "$base/sha256sums.txt"
  (cd "$OUT/vendor" && grep " $name\$" sha256sums.txt | sha256sum -c --quiet -) \
    || { echo "checksum mismatch for $name" >&2; exit 1; }
done

echo "==> archive"
tar czf "dist/iotrace-$VER-bundle.tar.gz" -C dist "iotrace-$VER"
(cd dist && sha256sum "iotrace-$VER-bundle.tar.gz" > "iotrace-$VER-bundle.tar.gz.sha256")
du -h "dist/iotrace-$VER-bundle.tar.gz"
echo "wheel sets: $(ls "$OUT/wheels" | tr '\n' ' ')"
