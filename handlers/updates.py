"""Update checking for COD and plugins.

COD:     release-based — offers the highest GitHub release on the local
         VERSION's channel when it is newer than VERSION; apply installs the
         release's unmet Python requirements before swapping it in.
Plugins: git-based     — compares HEAD against origin/<branch>, where <branch>
         is the branch catpilot is on.
"""
import asyncio
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

import aiohttp
from aiohttp import web

logger = logging.getLogger("connect")

from config import (COD_DIR, PLUGINS_REPO_DIR as PLUGIN_REPO_DIR, OPENPILOT_DIR,
                     BUILD_HASH_FILE)

VERSION_FILE = os.path.join(COD_DIR, 'VERSION')
GITHUB_REPO = 'catpilot-dev/connect-on-device'
GITHUB_API = f'https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=100'

CACHE_TTL = 600  # 10 minutes
FETCH_TIMEOUT = 15  # seconds
PIP_INSTALL_TIMEOUT = 300  # seconds, whole pip run during a self-update

_cache = {"result": None, "timestamp": 0}


# ─── Version helpers ─────────────────────────────────────────────────

def _read_local_version():
    """Read local COD version from VERSION file."""
    try:
        return open(VERSION_FILE).read().strip()
    except FileNotFoundError:
        return '0.0.0'


def _parse_version(tag):
    """Strip leading 'v' and return version string."""
    return tag.strip().lstrip('v')


def _channel(version):
    """Channel of a version: everything before the date, 'X.Y' or 'X.Y.Z'.

    The channel is the catpilot release the build targets (see
    plugins/docs/RELEASE_PROCESS.md) — bootstrap releases are tagged vX.Y[.Z],
    rolling releases vX.Y[.Z]-YYYY.MM.DD on the same channel. Channels are
    compared as whole names: 1.0 and 1.0.1 are different releases.
    """
    return version.split('-', 1)[0]


_VERSION_RE = re.compile(r'(\d+)\.(\d+)(?:\.(\d+))?(?:-(\d{4})\.(\d{2})\.(\d{2}))?')


def _version_key(version):
    """Sort key for 'X.Y[.Z]' or 'X.Y[.Z]-YYYY.MM.DD'; None if it doesn't parse.

    A bootstrap release sorts below every rolling release of the same channel;
    rolling releases sort by date.
    """
    m = _VERSION_RE.fullmatch(version)
    if not m:
        return None
    base = tuple(int(g) for g in m.group(1, 2, 3) if g is not None)
    if m.group(4) is None:
        return base, (0,)
    return base, (1,) + tuple(int(g) for g in m.group(4, 5, 6))


def _pick_channel_release(releases, channel):
    """Highest-versioned release on the given channel, or None.

    A device must only self-update within its channel: releases for another
    catpilot base (say v0.11.2 while this device runs the v0.11.1 base) are
    built against different hook contracts and must never be offered. The pick
    goes by parsed version, not list position — a pulled or reordered release
    must not change which one wins. Tags that don't parse are ignored.
    """
    best, best_key = None, None
    for rel in releases:
        if rel.get('draft') or rel.get('prerelease'):
            continue
        version = _parse_version(rel.get('tag_name', ''))
        key = _version_key(version)
        if key is None or _channel(version) != channel:
            continue
        if best_key is None or key > best_key:
            best, best_key = rel, key
    return best


def _is_newer(candidate, local):
    """True when release version `candidate` should replace `local`.

    Strictly newer by version. A local VERSION that doesn't parse (dev or odd
    install) can't be compared, so any different release is offered.
    """
    local_key = _version_key(local)
    if local_key is None:
        return candidate != local
    return _version_key(candidate) > local_key


# ─── COD: GitHub release check ──────────────────────────────────────

async def _check_cod_release():
    """Check GitHub releases for a newer COD version on this device's channel.

    Only releases matching the local channel (vX.Y[.Z] or
    vX.Y[.Z]-YYYY.MM.DD with the same X.Y[.Z]) are considered — never the globally latest release, which
    may target a newer catpilot base. Returns status dict or None on failure.
    """
    local = _read_local_version()
    try:
        timeout = aiohttp.ClientTimeout(total=FETCH_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(GITHUB_API) as resp:
                if resp.status != 200:
                    # No releases, rate-limited, or network error
                    return {'available': False, 'current': local, 'latest': local, 'summary': ''}
                releases = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return {'available': False, 'current': local, 'latest': local, 'summary': ''}

    data = _pick_channel_release(releases if isinstance(releases, list) else [], _channel(local))
    if data is None:
        return {'available': False, 'current': local, 'latest': local, 'summary': ''}

    latest = _parse_version(data.get('tag_name', ''))
    available = _is_newer(latest, local)

    # Find the tarball asset (cod-v<version>.tar.gz). GitHub's auto-generated
    # source tarball (tarball_url) is not the release layout — no built static/,
    # no rolling VERSION — so it must never be applied.
    download_url = None
    for asset in data.get('assets') or []:
        if asset['name'].endswith('.tar.gz'):
            download_url = asset['browser_download_url']
            break
    if not download_url:
        if available:
            logger.warning("COD release %s has no .tar.gz release asset; not offering it as an update",
                           data.get('tag_name', ''))
        return {'available': False, 'current': local, 'latest': local, 'summary': ''}

    return {
        'available': available,
        'current': local,
        'latest': latest,
        'summary': (data.get('body') or '').strip()[:500],
        'download_url': download_url,
        'tag': data.get('tag_name', ''),
    }


# ─── Plugins: git-based check ───────────────────────────────────────

async def _git_rev_parse(repo_dir, ref='HEAD'):
    """Get short commit hash for a ref."""
    proc = await asyncio.create_subprocess_exec(
        'git', '-C', repo_dir, 'rev-parse', '--short', ref,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    if proc.returncode != 0:
        return None
    return stdout.decode().strip()


async def _git_current_branch(repo_dir):
    """Get the current branch name."""
    proc = await asyncio.create_subprocess_exec(
        'git', '-C', repo_dir, 'rev-parse', '--abbrev-ref', 'HEAD',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    if proc.returncode != 0:
        return 'main'
    return stdout.decode().strip() or 'main'


async def _git_fetch(repo_dir, timeout=FETCH_TIMEOUT):
    """Fetch from origin with timeout. Returns True on success."""
    try:
        proc = await asyncio.create_subprocess_exec(
            'git', '-C', repo_dir, 'fetch', 'origin',
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode == 0
    except asyncio.TimeoutError:
        proc.kill()
        return False


async def _git_log_summary(repo_dir, branch, max_lines=5):
    """Get oneline log of commits between HEAD and origin/<branch>."""
    proc = await asyncio.create_subprocess_exec(
        'git', '-C', repo_dir, 'log', '--oneline', f'-{max_lines}', f'HEAD..origin/{branch}',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    if proc.returncode != 0:
        return ''
    return stdout.decode().strip()


async def _get_target_branch():
    """Get the target branch for plugins — aligned to catpilot's branch."""
    if os.path.isdir(os.path.join(OPENPILOT_DIR, '.git')):
        catpilot_branch = await _git_current_branch(OPENPILOT_DIR)
        return catpilot_branch
    return await _git_current_branch(PLUGIN_REPO_DIR)


async def _check_plugins():
    """Check plugin git repo for updates. Returns status dict or None."""
    if not os.path.isdir(os.path.join(PLUGIN_REPO_DIR, '.git')):
        return None

    branch = await _get_target_branch()

    if not await _git_fetch(PLUGIN_REPO_DIR):
        current = await _git_rev_parse(PLUGIN_REPO_DIR, 'HEAD')
        return {'available': False, 'current': current, 'latest': current, 'summary': '', 'branch': branch}

    current = await _git_rev_parse(PLUGIN_REPO_DIR, 'HEAD')
    latest = await _git_rev_parse(PLUGIN_REPO_DIR, f'origin/{branch}')

    if not current or not latest:
        return None

    available = current != latest
    summary = await _git_log_summary(PLUGIN_REPO_DIR, branch) if available else ''

    return {
        'available': available,
        'current': current,
        'latest': latest,
        'summary': summary,
        'branch': branch,
    }


# ─── HTTP handlers ───────────────────────────────────────────────────

async def handle_updates_check(request: web.Request) -> web.Response:
    """GET /v1/updates/check — check COD releases and plugin repo for updates."""
    now = time.time()
    if _cache["result"] and (now - _cache["timestamp"]) < CACHE_TTL:
        return web.json_response(_cache["result"])

    cod_task = _check_cod_release()
    plugins_task = _check_plugins()
    cod_result, plugins_result = await asyncio.gather(cod_task, plugins_task)

    # Strip download_url from response (internal use only)
    cod_public = None
    if cod_result:
        cod_public = {k: v for k, v in cod_result.items() if k not in ('download_url', 'tag')}

    result = {
        'cod': cod_public,
        'plugins': plugins_result,
    }
    # Store full result (with download_url) for apply
    _cache["result"] = {
        'cod': cod_result,
        'plugins': plugins_result,
    }
    _cache["timestamp"] = now

    return web.json_response(result)


# ─── COD apply: download + extract release ───────────────────────────

async def _apply_cod_update(release_info, reasons=None):
    """Download release tarball and extract over COD_DIR.

    Returns True on success. When the release's Python requirements can't be
    installed, the update is aborted with the old install intact and, if
    `reasons` is a list, the cause is appended to it for the API response.
    """
    download_url = release_info.get('download_url')
    if not download_url:
        logger.error("COD update: no download URL in release")
        return False

    try:
        timeout = aiohttp.ClientTimeout(total=120)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(download_url) as resp:
                if resp.status != 200:
                    logger.error("COD download failed: HTTP %d", resp.status)
                    return False
                tarball_bytes = await resp.read()
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.error("COD download error: %s", e)
        return False

    try:
        await asyncio.get_running_loop().run_in_executor(
            None, _install_release, tarball_bytes, COD_DIR)
    except RequirementsError as e:
        logger.error("COD update aborted: %s", e)
        if reasons is not None:
            reasons.append(str(e))
        return False
    except Exception:
        logger.exception("COD update extraction failed")
        return False

    logger.info("COD update extracted to %s", COD_DIR)
    return True


class RequirementsError(Exception):
    """The new release's Python requirements could not be installed."""


def _run_command(argv, timeout):
    """Run argv; return (returncode, combined stdout/stderr). Blocking.

    On timeout the process gets SIGTERM first (sudo relays it to pip, which a
    SIGKILL to sudo would orphan), then SIGKILL; TimeoutExpired is re-raised.
    """
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
        raise
    return proc.returncode, (out or b'').decode(errors='replace')


def _unmet_requirements(path):
    """requirements.txt entries this interpreter's environment doesn't satisfy.

    The check setup_service.sh runs at boot. If the checker itself can't run,
    that counts as unmet — boot does the same — and pip gets to decide.
    """
    try:
        import requirements_check
        return requirements_check.unmet(path)
    except Exception as e:
        return [f"requirements check failed: {e}"]


def _rootfs_readonly():
    try:
        rc, out = _run_command(['findmnt', '-no', 'OPTIONS', '/'], 10)
    except (OSError, subprocess.SubprocessError):
        return False
    return rc == 0 and 'ro' in out.strip().split(',')


def _pip_install(requirements_path):
    """Install requirements_path the way setup_service.sh does at boot.

    Same pip invocation, into the interpreter this server runs under (the
    one the re-exec will use); / is remounted rw only for the duration if it
    was read-only. Blocking. Raises RequirementsError on failure or timeout.
    """
    argv = ['sudo', '-n', sys.executable, '-m', 'pip', 'install',
            '--disable-pip-version-check', '--root-user-action=ignore',
            '--no-cache-dir', '--timeout', '10', '--retries', '1',
            '-r', requirements_path]
    was_ro = _rootfs_readonly()
    if was_ro:
        try:
            _run_command(['sudo', '-n', 'mount', '-o', 'remount,rw', '/'], 30)
        except (OSError, subprocess.SubprocessError):
            logger.warning("COD update: could not remount / rw for pip")
    try:
        rc, out = _run_command(argv, PIP_INSTALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RequirementsError(
            f"could not install its Python requirements: pip timed out after "
            f"{PIP_INSTALL_TIMEOUT}s") from None
    except OSError as e:
        raise RequirementsError(f"could not install its Python requirements: {e}") from None
    finally:
        if was_ro:
            try:
                _run_command(['sudo', '-n', 'mount', '-o', 'remount,ro', '/'], 30)
            except (OSError, subprocess.SubprocessError):
                logger.warning("COD update: could not remount / ro after pip")
    if out.strip():
        logger.info("COD update pip output:\n%s", out.strip()[-4000:])
    if rc != 0:
        tail = out.strip()[-300:]
        raise RequirementsError(
            f"could not install its Python requirements (pip exit {rc})"
            + (f": {tail}" if tail else ''))


def _ensure_requirements(release_dir):
    """Install the release's unmet requirements, if any. Blocking.

    A release without requirements.txt (older layouts) is left as it was.
    Raises RequirementsError when pip fails.
    """
    path = os.path.join(release_dir, 'requirements.txt')
    if not os.path.isfile(path):
        return
    missing = _unmet_requirements(path)
    if not missing:
        return
    logger.info("COD update: installing unmet requirements: %s", '; '.join(missing))
    _pip_install(path)


def _remove_path(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


def _install_release(tarball_bytes, cod_dir):
    """Extract a release tarball and swap its top-level items into cod_dir.

    Blocking; run in an executor. Every item is first copied next to its
    destination (same filesystem), then swapped in by rename. The replaced
    items are kept until all swaps succeeded and are put back if any step
    fails, so an error partway (ENOSPC, ...) cannot leave COD unimportable.
    Raises on failure.
    """
    staging = tempfile.mkdtemp(prefix='cod_update_')
    staged = []    # (new, dst)
    swapped = []   # [dst, old or None, new_installed]
    try:
        tarball_path = os.path.join(staging, 'release.tar.gz')
        with open(tarball_path, 'wb') as f:
            f.write(tarball_bytes)

        extract_dir = os.path.join(staging, 'extract')
        with tarfile.open(tarball_path, 'r:gz') as tar:
            tar.extractall(extract_dir, filter='data')

        # Release assets extract to a single connect-on-device/ directory;
        # a flat tarball is accepted too. Find the right root.
        extracted_dirs = [
            d for d in os.listdir(extract_dir)
            if os.path.isdir(os.path.join(extract_dir, d))
        ]
        if len(extracted_dirs) == 1:
            src = os.path.join(extract_dir, extracted_dirs[0])
        else:
            src = extract_dir

        # The new code must be importable when the server re-execs, and pip
        # otherwise only runs at boot — so install what it needs now, before
        # anything in cod_dir is touched. Raises RequirementsError to abort.
        _ensure_requirements(src)

        # Replace everything the release ships (handlers/, static/, root
        # modules, VERSION, ...). A fixed whitelist here once made rolling
        # updates half-apply: a release touching server.py would bump VERSION
        # while leaving the old code running. Device-local state not present
        # in the tarball is untouched.
        for item in os.listdir(src):
            src_item = os.path.join(src, item)
            new = os.path.join(cod_dir, f'.{item}.cod-new')
            _remove_path(new)
            staged.append((new, os.path.join(cod_dir, item)))
            if os.path.isdir(src_item) and not os.path.islink(src_item):
                shutil.copytree(src_item, new, symlinks=True)
            else:
                shutil.copy2(src_item, new, follow_symlinks=False)

        for new, dst in staged:
            old = os.path.join(cod_dir, f'.{os.path.basename(dst)}.cod-old')
            _remove_path(old)
            if os.path.lexists(dst):
                os.rename(dst, old)
            else:
                old = None
            entry = [dst, old, False]
            swapped.append(entry)
            os.rename(new, dst)
            entry[2] = True
    except BaseException:
        for dst, old, new_installed in reversed(swapped):
            try:
                if new_installed:
                    _remove_path(dst)
                if old:
                    os.rename(old, dst)
            except OSError:
                logger.exception("COD update rollback: could not restore %s", dst)
        raise
    else:
        for _, old, _ in swapped:
            if old:
                try:
                    _remove_path(old)
                except OSError:
                    logger.warning("COD update: could not remove %s", old)
    finally:
        for new, _ in staged:
            try:
                _remove_path(new)
            except OSError:
                pass
        shutil.rmtree(staging, ignore_errors=True)


# ─── Plugin apply: git reset + install.sh ────────────────────────────

async def _apply_plugin_update():
    """Pull plugin updates: align to catpilot branch, reset + run install.sh.

    Returns dict with ok, changed keys.
    """
    head_before = await _git_rev_parse(PLUGIN_REPO_DIR, 'HEAD')
    branch = await _get_target_branch()

    proc = await asyncio.create_subprocess_exec(
        'git', '-C', PLUGIN_REPO_DIR, 'reset', '--hard', f'origin/{branch}',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    stdout, _ = await proc.communicate()
    if proc.returncode != 0:
        return {'ok': False, 'error': stdout.decode(errors='replace')}

    install_script = os.path.join(PLUGIN_REPO_DIR, 'install.sh')
    if os.path.isfile(install_script):
        proc = await asyncio.create_subprocess_exec(
            'bash', install_script, '--target', OPENPILOT_DIR,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode != 0:
            return {'ok': False, 'error': stdout.decode(errors='replace')}

    head_after = await _git_rev_parse(PLUGIN_REPO_DIR, 'HEAD')
    changed = head_before != head_after

    if changed:
        try:
            os.remove(BUILD_HASH_FILE)
        except FileNotFoundError:
            pass

    return {'ok': True, 'changed': changed}


async def handle_updates_apply(request: web.Request) -> web.Response:
    """POST /v1/updates/apply — download COD release and/or pull plugin updates."""
    cod_updated = False
    plugins_updated = False
    reboot_required = False
    errors = []

    # Use internal cache (includes download_url) if fresh, otherwise re-check
    now = time.time()
    if _cache["result"] and (now - _cache["timestamp"]) < CACHE_TTL:
        status = _cache["result"]
    else:
        cod_status = await _check_cod_release()
        plugins_status = await _check_plugins()
        status = {'cod': cod_status, 'plugins': plugins_status}

    # Update COD via release download
    if status.get('cod') and status['cod'].get('available'):
        reasons = []
        cod_updated = await _apply_cod_update(status['cod'], reasons=reasons)
        if not cod_updated:
            why = f": {reasons[0]}" if reasons else ''
            errors.append(f"COD update to {status['cod'].get('latest', '?')} failed{why}; "
                          "the installed version was kept (see COD log)")

    # Update plugins via git
    if status.get('plugins') and status['plugins'].get('available'):
        result = await _apply_plugin_update()
        if result['ok']:
            plugins_updated = True
            reboot_required = result.get('changed', False)
            logger.info("Plugins updated (reboot_required=%s)", reboot_required)
        else:
            detail = (result.get('error') or '').strip()
            logger.error("Plugin update failed: %s", detail)
            errors.append("Plugin update failed" + (f": {detail[-500:]}" if detail else ''))

    # Clear cache
    _cache["result"] = None
    _cache["timestamp"] = 0

    # Schedule server restart if COD was updated (new code needs re-exec)
    if cod_updated:
        asyncio.get_event_loop().call_later(3, _restart_server)

    body = {
        'status': 'error' if errors else 'ok',
        'cod_updated': cod_updated,
        'plugins_updated': plugins_updated,
        'reboot_required': reboot_required,
    }
    if errors:
        body['error'] = '; '.join(errors)
        return web.json_response(body, status=500)
    return web.json_response(body)


def _restart_server():
    """Re-exec the server process to pick up COD code changes."""
    logger.info("Restarting COD server after update...")
    os.execv(sys.executable, [sys.executable] + sys.argv)
