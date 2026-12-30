"""Test sandbox: no network, no writes outside the temp dir.

COD talks to GitHub and installs over its own directory, so a test that forgets
a mock can download the published release and unpack it over the checkout (or,
run on a device, over the live install). This is a Python audit hook: it sees
every socket, file and process operation of the test process, whatever the code
under test imports or patches, and it cannot be removed again.

A refused operation raises Blocked (an OSError) and is also recorded, because
COD catches OSError in many places; conftest fails the test from the record.

Child processes are outside the hook. They get an environment in which git only
speaks `file`, pip has no index and HTTP goes to a closed proxy, and the
commands that exist to leave the sandbox cannot be spawned at all.
"""

import ipaddress
import os
import sys
import tempfile
from pathlib import Path

REPO = os.path.realpath(Path(__file__).resolve().parent.parent)

violations: list[str] = []

_temp_roots = [os.path.realpath(tempfile.gettempdir())]
_guard_files = False   # network is refused always; files only while a test runs
_installed = False

CHILD_ENV = {
  'GIT_ALLOW_PROTOCOL': 'file',
  'GIT_TERMINAL_PROMPT': '0',
  'PIP_NO_INDEX': '1',
  'http_proxy': 'http://127.0.0.1:9',
  'https_proxy': 'http://127.0.0.1:9',
  'HTTP_PROXY': 'http://127.0.0.1:9',
  'HTTPS_PROXY': 'http://127.0.0.1:9',
  'no_proxy': 'localhost,127.0.0.1,::1',
}

# Programs that reach the network or change the host.
FORBIDDEN_PROGRAMS = {
  'curl', 'wget', 'ssh', 'scp', 'sftp', 'rsync', 'gh', 'pip', 'pip3',
  'sudo', 'su', 'mount', 'reboot', 'poweroff', 'shutdown', 'systemctl', 'hostnamectl',
}

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

# event -> ((path arg index, dir_fd arg index or None), ...)
_PATH_EVENTS = {
  'os.mkdir': ((0, 2),),
  'os.remove': ((0, 1),),
  'os.rmdir': ((0, 1),),
  'os.rename': ((0, 2), (1, 3)),
  'os.link': ((1, 3),),
  'os.symlink': ((1, 2),),
  'os.chmod': ((0, 2),),
  'os.chown': ((0, 3),),
  'os.utime': ((0, 3),),
  'os.truncate': ((0, None),),
  'os.setxattr': ((0, None),),
  'os.removexattr': ((0, None),),
}


class Blocked(OSError):
  pass


def _refuse(what):
  violations.append(what)
  raise Blocked(f"test sandbox: refused {what}")


def _is_local_host(host):
  if isinstance(host, (bytes, bytearray)):
    host = host.decode(errors='replace')
  if host in (None, '', 'localhost'):
    return True
  try:
    ip = ipaddress.ip_address(host.split('%', 1)[0])
  except ValueError:
    return False
  return ip.is_loopback or ip.is_unspecified


def _inside(path, root):
  return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def may_write(path):
  """True for paths a test may create, change or delete."""
  path = os.path.realpath(path)
  if path == os.devnull or f'{os.sep}__pycache__' in path:
    return True
  # The checkout is off limits even when it lives under the temp dir.
  if _inside(path, REPO):
    return False
  return any(_inside(path, root) for root in _temp_roots)


def _check_path(event, path, dir_fd=None):
  if isinstance(path, int):
    return   # already-open descriptor
  path = os.fsdecode(os.fspath(path))
  if isinstance(dir_fd, int) and dir_fd >= 0 and not os.path.isabs(path):
    try:
      path = os.path.join(os.readlink(f'/proc/self/fd/{dir_fd}'), path)
    except OSError:
      pass
  if not may_write(path):
    _refuse(f"{event} {path}")


def _program_names(args):
  """Basename of argv[0], plus 'pip' for `python -m pip`."""
  if isinstance(args, (str, bytes, os.PathLike)):
    args = [args]
  argv = [os.fsdecode(os.fspath(a)) for a in args]
  names = [os.path.basename(argv[0].split()[0])] if argv and argv[0].split() else []
  if any(a == '-m' and b == 'pip' for a, b in zip(argv, argv[1:])):
    names.append('pip')
  return names


def _audit(event, args):
  if event.startswith('socket.'):
    if event in ('socket.connect', 'socket.sendto', 'socket.sendmsg'):
      address = args[1]
      if isinstance(address, tuple) and not _is_local_host(address[0]):
        _refuse(f"network {event} {address[0]}:{address[1]}")
    elif event in ('socket.getaddrinfo', 'socket.gethostbyname'):
      if not _is_local_host(args[0]):
        _refuse(f"network name lookup {args[0]}")
  elif event == 'subprocess.Popen':
    for name in _program_names(args[1]):
      if name in FORBIDDEN_PROGRAMS:
        _refuse(f"process {name}")
  elif event in ('os.system', 'os.exec'):
    _refuse(f"{event} {args[0]!r}")
  elif not _guard_files:
    return
  elif event == 'open':
    path, mode, flags = args
    if (mode and any(c in mode for c in 'wax+')) or (flags or 0) & _WRITE_FLAGS:
      _check_path(event, path)
  elif event in _PATH_EVENTS:
    for path_i, fd_i in _PATH_EVENTS[event]:
      _check_path(event, args[path_i], None if fd_i is None else args[fd_i])


def install():
  """Arm the hook (once per process)."""
  global _installed
  if _installed:
    return
  _installed = True
  os.environ.update(CHILD_ENV)
  sys.addaudithook(_audit)


def add_temp_root(path):
  _temp_roots.append(os.path.realpath(path))


def guard_files(on):
  global _guard_files
  _guard_files = on
