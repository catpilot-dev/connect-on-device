"""First boot without network: COD's requirements come from the release payload.

A release branch carries wheels in <openpilot>/payload/wheels and their sha256
in payload/manifest.json. setup_service.sh installs from those first and goes
to the network only for what is still missing afterwards.

The end-to-end tests run the real setup_service.sh with the real pip on tiny
generated wheels; sudo, findmnt, nohup, pkill and friends are stand-ins.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import zipfile
from pathlib import Path

import pytest

import payload_install

REPO = Path(__file__).resolve().parent.parent


def _wheel(directory, name, version, requires=()):
  """A minimal installable wheel; returns its path."""
  directory.mkdir(parents=True, exist_ok=True)
  module = name.replace('-', '_')
  info = f"{module}-{version}.dist-info"
  metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
  metadata += "".join(f"Requires-Dist: {r}\n" for r in requires)
  path = directory / f"{module}-{version}-py3-none-any.whl"
  files = {
    f"{module}/__init__.py": "",
    f"{info}/METADATA": metadata,
    f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
  }
  files[f"{info}/RECORD"] = "".join(f"{f},,\n" for f in [*files, f"{info}/RECORD"])
  with zipfile.ZipFile(path, 'w') as z:
    for f, data in files.items():
      z.writestr(f, data)
  return path


def _sha(path):
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(payload, wheels, **extra):
  (payload / "manifest.json").write_text(json.dumps(
    {"format": 1, "channel": "v1.0", "wheels": wheels, **extra}))


# ─── Which wheels are trusted ────────────────────────────────────────

class TestVerifiedWheels:
  @pytest.fixture
  def payload(self, tmp_path):
    d = tmp_path / "payload"
    (d / "wheels").mkdir(parents=True)
    return d

  def test_only_matching_sha_is_used(self, payload):
    good = _wheel(payload / "wheels", "codfake-a", "1.0")
    bad = _wheel(payload / "wheels", "codfake-b", "1.0")
    _wheel(payload / "wheels", "codfake-unlisted", "1.0")
    _manifest(payload, {good.name: _sha(good), bad.name: "0" * 64,
                        "codfake_gone-1.0-py3-none-any.whl": "0" * 64})
    assert payload_install.verified_wheels(payload) == [good]

  def test_manifest_names_cannot_leave_the_wheel_directory(self, payload):
    outside = _wheel(payload, "codfake-a", "1.0")
    _manifest(payload, {f"../{outside.name}": _sha(outside)})
    assert payload_install.verified_wheels(payload) == []

  @pytest.mark.parametrize("text", [None, "not json", "[]", "{}", '{"wheels": []}'])
  def test_no_usable_manifest_means_no_wheels(self, payload, text):
    _wheel(payload / "wheels", "codfake-a", "1.0")
    if text is not None:
      (payload / "manifest.json").write_text(text)
    assert payload_install.verified_wheels(payload) == []


class TestInstall:
  """install() with pip replaced."""

  @pytest.fixture
  def setup(self, tmp_path, monkeypatch):
    payload = tmp_path / "payload"
    (payload / "wheels").mkdir(parents=True)
    wheels = [_wheel(payload / "wheels", n, "1.0") for n in ("codfake-a", "codfake-b")]
    _manifest(payload, {w.name: _sha(w) for w in wheels})
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("codfake-a==1.0\ncodfake-b==1.0\ncodfake-c==1.0\n")

    installed, calls = set(), []

    def fake_missing(path):
      return [r for r in ("codfake-a==1.0", "codfake-b==1.0", "codfake-c==1.0") if r not in installed]

    def fake_pip(links, requirements):
      calls.append((sorted(p.name for p in Path(links).iterdir()), list(requirements)))
      if "codfake-c==1.0" in requirements:
        return False   # not in the payload: pip rejects the whole request
      installed.update(requirements)
      return True

    monkeypatch.setattr(payload_install, "_missing", fake_missing)
    monkeypatch.setattr(payload_install, "_pip_offline", fake_pip)
    return payload, reqs, wheels, calls

  def test_one_absent_package_does_not_block_the_others(self, setup):
    payload, reqs, wheels, calls = setup
    assert payload_install.install(payload, reqs) == ["codfake-c==1.0"]
    assert [c[1] for c in calls] == [
      ["codfake-a==1.0", "codfake-b==1.0", "codfake-c==1.0"],
      ["codfake-a==1.0"], ["codfake-b==1.0"], ["codfake-c==1.0"],
    ]
    assert calls[0][0] == sorted(w.name for w in wheels)

  def test_nothing_verified_means_no_pip(self, setup):
    payload, reqs, _, calls = setup
    (payload / "manifest.json").unlink()
    assert len(payload_install.install(payload, reqs)) == 3
    assert calls == []

  def test_pip_is_offline_and_time_limited(self, monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(payload_install.subprocess, "run",
                        lambda argv: seen.append(argv) or subprocess.CompletedProcess(argv, 0))
    assert payload_install._pip_offline(tmp_path, ["codfake-a==1.0"]) is True
    [argv] = seen
    assert argv[:5] == ['sudo', '-n', 'timeout', str(payload_install.PIP_TIMEOUT), sys.executable]
    assert '--no-index' in argv and argv[argv.index('--find-links') + 1] == str(tmp_path)
    assert argv[-1] == "codfake-a==1.0"


# ─── setup_service.sh, end to end ───────────────────────────────────

STUBS = {
  "sudo": """echo "$*" >> "$STATE/sudo.log"
[ "$1" = "-n" ] && shift
[ "$1" = "timeout" ] && shift 2
case "$1" in *python*) shift; exec "$FAKE_PY" "$@" ;; esac
# setcap writes to /usr/bin: it fails while / is read-only
case "$*" in
  "mount -o remount,rw /") touch "$STATE/rw" ;;
  "mount -o remount,ro /") rm -f "$STATE/rw" ;;
  setcap*) [ -e "$STATE/rw" ] || exit 1; touch "$STATE/cap" ;;
esac
exit 0""",
  "findmnt": '[ -e "$STATE/rw" ] && echo rw,relatime || echo ro,relatime',
  "getcap": '[ -e "$STATE/cap" ] && echo "$1 cap_net_bind_service=ep"; exit 0',
  # the avahi probe reads this host's config; keep it out of the test
  "grep": 'case "$*" in *avahi*) exit 1 ;; esac\nexec /usr/bin/grep "$@"',
  "hostname": "echo catpilot",
  "readlink": "echo /nonexistent/python",
  **{name: "exit 0" for name in ("hostnamectl", "systemctl", "pkill", "nohup", "setcap", "mount")},
}

FAKE_PY = """if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then
  shift 2
  echo "$*" >> "$STATE/pip.log"
  case " $* " in
    *" --no-index "*) exec "$REAL_PY" -m pip "$@" --prefix "$PREFIX" ;;
  esac
  # the "network": a local directory stands in for the package index
  exec "$REAL_PY" -m pip "$@" --prefix "$PREFIX" --no-index --find-links "$INDEX"
fi
exec "$REAL_PY" "$@" """

REQUIREMENTS = "codfake-a==1.0\ncodfake-b==2.0\n"


def _script(path, body):
  path.write_text(f"#!/bin/sh\n{body}\n")
  path.chmod(0o755)


class Device:
  def __init__(self, root):
    self.cod = root / "cod"
    self.openpilot = root / "openpilot"
    self.payload = self.openpilot / "payload"
    self.index = root / "index"
    self.state = root / "state"
    self.prefix = root / "prefix"
    self.bin = root / "bin"
    for d in (self.cod, self.openpilot, self.index, self.state, self.prefix, self.bin):
      d.mkdir()
    for name in ("setup_service.sh", "requirements_check.py", "payload_install.py", "config.py"):
      shutil.copy(REPO / name, self.cod / name)
    (self.cod / "requirements.txt").write_text(REQUIREMENTS)
    for name, body in STUBS.items():
      _script(self.bin / name, body)
    _script(self.bin / "fakepython", FAKE_PY)
    _wheel(self.index, "codfake-a", "1.0", requires=["codfake-dep==0.1"])
    _wheel(self.index, "codfake-b", "2.0")
    _wheel(self.index, "codfake-dep", "0.1")

  def ship(self, *names):
    """Put these index wheels into the payload, with their right sha256."""
    (self.payload / "wheels").mkdir(parents=True, exist_ok=True)
    wheels = {}
    for name in names:
      [src] = self.index.glob(f"{name.replace('-', '_')}-*.whl")
      wheels[src.name] = _sha(Path(shutil.copy(src, self.payload / "wheels")))
    _manifest(self.payload, wheels)

  def boot(self):
    site = sysconfig.get_path('purelib', vars={'base': str(self.prefix), 'platbase': str(self.prefix)})
    env = {
      **os.environ,
      "PATH": f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
      "HOME": str(self.state), "TMPDIR": str(self.state), "PYTHONPATH": site,
      "PYTHONDONTWRITEBYTECODE": "1",
      "PYTHON_BIN": str(self.bin / "fakepython"), "REAL_PY": sys.executable,
      "FAKE_PY": str(self.bin / "fakepython"),
      "OPENPILOT_DIR": str(self.openpilot), "COD_LOG": str(self.state / "connect.log"),
      "STATE": str(self.state), "PREFIX": str(self.prefix), "INDEX": str(self.index),
    }
    out = subprocess.run(["bash", str(self.cod / "setup_service.sh")],
                         env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    self.site = Path(site)

  def installed(self):
    return sorted(p.name.removesuffix(".dist-info") for p in self.site.glob("*.dist-info"))

  def _lines(self, name):
    path = self.state / name
    return path.read_text().splitlines() if path.exists() else []

  def pip_calls(self):
    return self._lines("pip.log")

  def network_calls(self):
    return [c for c in self.pip_calls() if "--no-index" not in c]

  def mounts(self):
    return [c.split()[2] for c in self._lines("sudo.log") if c.startswith("mount ")]

  def log(self):
    return "\n".join(self._lines("connect.log"))


ALL = ["codfake_a-1.0", "codfake_b-2.0", "codfake_dep-0.1"]


@pytest.fixture
def device(tmp_path):
  return Device(tmp_path)


def _todays_pip_call(device):
  return ("install --disable-pip-version-check --root-user-action=ignore --no-cache-dir "
          f"--timeout 10 --retries 1 -r {device.cod}/requirements.txt")


class TestFirstBoot:
  def test_complete_payload_needs_no_network(self, device):
    device.ship("codfake-a", "codfake-b", "codfake-dep")
    (device.state / "cap").touch()
    device.boot()
    assert device.installed() == ALL, device.log()
    assert device.network_calls() == []
    assert device.mounts() == ["remount,rw", "remount,ro"]

  def test_network_only_for_what_the_payload_lacks(self, device):
    device.ship("codfake-a", "codfake-dep")   # no codfake-b
    device.boot()
    assert device.installed() == ALL, device.log()
    assert device.network_calls() == [_todays_pip_call(device)]
    [network_result] = [l for l in device.log().splitlines() if l.startswith("Successfully installed")][-1:]
    assert network_result == "Successfully installed codfake-b-2.0"

  def test_wheel_with_wrong_sha_is_not_installed_from_the_payload(self, device):
    device.ship("codfake-a", "codfake-b", "codfake-dep")
    [tampered] = (device.payload / "wheels").glob("codfake_b-*.whl")
    with zipfile.ZipFile(tampered, 'a') as z:
      z.writestr("codfake_b/extra.py", "raise SystemExit('tampered')")
    device.boot()
    assert device.installed() == ALL, device.log()
    assert not (device.site / "codfake_b" / "extra.py").exists()
    assert "sha256 mismatch" in device.log()
    assert len(device.network_calls()) == 1

  def test_no_payload_is_todays_behaviour(self, device):
    (device.state / "cap").touch()
    device.boot()
    assert device.installed() == ALL, device.log()
    assert device.pip_calls() == [_todays_pip_call(device)]
    assert device.mounts() == ["remount,rw", "remount,ro"]

  def test_broken_manifest_falls_back_to_the_network(self, device):
    device.ship("codfake-a", "codfake-b", "codfake-dep")
    (device.payload / "manifest.json").write_text("{ truncated")
    device.boot()
    assert device.installed() == ALL, device.log()
    assert device.pip_calls() == [_todays_pip_call(device)]

  def test_nothing_unmet_runs_nothing(self, device):
    device.ship("codfake-a", "codfake-b", "codfake-dep")
    device.boot()
    (device.state / "pip.log").unlink()
    (device.state / "sudo.log").unlink()
    device.boot()
    assert device.pip_calls() == []
    assert device.mounts() == []


class TestRootStaysReadOnly:
  """/ is mounted ro by AGNOS; every step that opens it closes it again."""

  def _setcaps(self, device):
    return [c for c in device._lines("sudo.log") if c.startswith("setcap")]

  def test_first_boot_sets_the_capability_and_closes_root(self, device):
    device.ship("codfake-a", "codfake-b", "codfake-dep")
    device.boot()
    assert (device.state / "cap").exists()
    assert not (device.state / "rw").exists()

  def test_later_boots_do_not_touch_root(self, device):
    device.ship("codfake-a", "codfake-b", "codfake-dep")
    device.boot()
    (device.state / "sudo.log").unlink()
    device.boot()
    assert self._setcaps(device) == []
    assert device.mounts() == []

  def test_a_writable_root_is_left_writable(self, device):
    device.ship("codfake-a", "codfake-b", "codfake-dep")
    (device.state / "rw").touch()
    device.boot()
    assert device.mounts() == []
    assert (device.state / "rw").exists()
