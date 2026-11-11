"""The "is a user HUD render running" check shared by the background workers."""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.mark.parametrize("module", ["screenshot_worker", "clips", "handlers", "server"])
def test_module_imports_first_in_a_fresh_interpreter(module):
    """Each entry module must import on its own, whatever was imported before it."""
    result = subprocess.run([sys.executable, "-c", f"import {module}"],
                            cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-600:]


@pytest.fixture
def tasks():
    import handlers.hud as hud
    saved = dict(hud._hud_prerender_tasks)
    hud._hud_prerender_tasks.clear()
    yield hud._hud_prerender_tasks
    hud._hud_prerender_tasks.clear()
    hud._hud_prerender_tasks.update(saved)


@pytest.mark.parametrize("task, busy", [
    ({"proc": None}, True),                                      # still spawning
    ({"proc": None, "cancelled": True}, False),                  # cancelled before it spawned
    ({"proc": SimpleNamespace(returncode=None)}, True),          # running
    ({"proc": SimpleNamespace(returncode=None), "cancelled": True}, True),  # being stopped, still alive
    ({"proc": SimpleNamespace(returncode=0)}, False),            # finished
])
def test_render_busy(tasks, task, busy):
    import clips
    import screenshot_worker
    tasks["dongle/route"] = task
    assert screenshot_worker._user_render_busy() is busy
    assert clips._user_render_busy() is busy


def test_render_busy_with_no_tasks(tasks):
    import clips
    import screenshot_worker
    assert screenshot_worker._user_render_busy() is False
    assert clips._user_render_busy() is False
