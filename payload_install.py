"""Install unmet requirements from the release's own wheels, without network.

A catpilot release branch carries COD's wheels in <openpilot>/payload/wheels
with their sha256 in payload/manifest.json, so a device's first boot does not
depend on Wi-Fi being up. setup_service.sh runs this before its network pip:

    python payload_install.py <payload dir>

Exit 0 when requirements.txt is satisfied afterwards, 1 otherwise; the network
pip then installs only what is still missing. A wheel is used only when its
sha256 matches the manifest.
"""

import hashlib
import importlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import requirements_check

PIP_TIMEOUT = 300  # seconds per pip run


def verified_wheels(payload):
    """The payload's wheels whose sha256 matches payload/manifest.json."""
    payload = Path(payload)
    try:
        wheels = json.loads((payload / "manifest.json").read_text())["wheels"]
        entries = sorted(wheels.items())
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        print(f"payload: no usable manifest.json ({e})")
        return []
    good = []
    for name, digest in entries:
        if os.path.basename(name) != name or not name.endswith(".whl"):
            continue
        path = payload / "wheels" / name
        try:
            with open(path, "rb") as f:
                actual = hashlib.file_digest(f, "sha256").hexdigest()
        except OSError as e:
            print(f"payload: {name} unreadable ({e})")
            continue
        if actual != digest:
            print(f"payload: {name} sha256 mismatch, not used")
            continue
        good.append(path)
    return good


def _missing(requirements_path):
    importlib.invalidate_caches()   # pip has just installed behind our back
    return [str(req) for req, _ in requirements_check.unmet_requirements(requirements_path)]


def _pip_offline(links, requirements):
    """pip install `requirements` from the directory `links` only."""
    sys.stdout.flush()
    argv = ['sudo', '-n', 'timeout', str(PIP_TIMEOUT), sys.executable, '-m', 'pip', 'install',
            '--disable-pip-version-check', '--root-user-action=ignore', '--no-cache-dir',
            '--no-index', '--find-links', str(links), *requirements]
    return subprocess.run(argv).returncode == 0


def install(payload, requirements_path):
    """Install what the payload can provide; returns the requirements still unmet."""
    missing = _missing(requirements_path)
    if not missing:
        return []
    wheels = verified_wheels(payload)
    if not wheels:
        return missing
    with tempfile.TemporaryDirectory(prefix="cod_wheels_") as links:
        # pip's find-links must not see the wheels that failed the check
        for wheel in wheels:
            os.symlink(wheel.resolve(), os.path.join(links, wheel.name))
        if not _pip_offline(links, missing):
            # pip installs all or nothing: one absent package must not send
            # the others to the network.
            for requirement in missing:
                if requirement in _missing(requirements_path):
                    _pip_offline(links, [requirement])
    return _missing(requirements_path)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    left = install(argv[0], requirements_check.DEFAULT_PATH)
    if left:
        print(f"payload: still unmet: {', '.join(left)}")
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
