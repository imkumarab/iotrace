"""Download a complete wheel set for a *target* Python/platform.

`pip download --python-version X --platform Y` still evaluates dependency markers
(e.g. `exceptiongroup; python_version < "3.11"`) against the machine running pip,
so a set built on Windows/3.12 misses what Linux/3.9 needs. This re-reads every
downloaded wheel's metadata, evaluates markers for the target, and fetches what is
missing until the set is closed.

    python fetch_wheels.py DEST PYVER ARCH ROOT_WHEEL
"""

from __future__ import annotations

import re
import subprocess
import sys
import zipfile
from pathlib import Path

try:
    from packaging.requirements import Requirement
except ImportError:  # pip always vendors it
    from pip._vendor.packaging.requirements import Requirement


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def download(dest: Path, pyver: str, arch: str, reqs: list[str]) -> None:
    subprocess.run(
        [sys.executable, "-m", "pip", "download", "--disable-pip-version-check", "-q",
         "-d", str(dest), "--only-binary=:all:", "--implementation", "cp",
         "--python-version", pyver, "--platform", f"manylinux2014_{arch}",
         "--platform", f"manylinux_2_17_{arch}", *reqs],
        check=True)


def wheel_requires(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as z:
        meta = next(n for n in z.namelist() if n.endswith(".dist-info/METADATA"))
        text = z.read(meta).decode("utf-8", "replace")
    return [line.split(":", 1)[1].strip() for line in text.splitlines()
            if line.startswith("Requires-Dist:")]


def main(dest: str, pyver: str, arch: str, root: str) -> None:
    dest_p = Path(dest)
    env = {"python_version": pyver, "python_full_version": pyver + ".0",
           "sys_platform": "linux", "platform_system": "Linux", "os_name": "posix",
           "platform_machine": arch, "implementation_name": "cpython",
           "platform_python_implementation": "CPython", "extra": ""}
    download(dest_p, pyver, arch, [root])
    for _ in range(10):
        have = {norm(p.name.split("-")[0]) for p in dest_p.glob("*.whl")}
        missing = set()
        for whl in dest_p.glob("*.whl"):
            for spec in wheel_requires(whl):
                r = Requirement(spec)
                if r.marker is not None and not r.marker.evaluate(env):
                    continue
                if norm(r.name) not in have:
                    missing.add(f"{r.name}{r.specifier}")
        if not missing:
            return
        print(f"   + {', '.join(sorted(missing))}")
        download(dest_p, pyver, arch, sorted(missing))
    raise SystemExit("dependency closure did not converge")


if __name__ == "__main__":
    main(*sys.argv[1:5])
