"""Tests for render_clip_headless.py helpers that don't need openpilot's UI.

openpilot v1.0 draws the UI on the CPU through raylib_nb. COD selects raylib_nb's
headless backend and reads the finished frame through gui_app.screen_frame().
"""

import json
import os
import sys
import types

import numpy as np
import pytest

import render_clip_headless as rch


def test_selects_headless_backend_even_if_another_is_set(monkeypatch):
    """On AGNOS the default backend opens the display (DRM master), which would
    fight the live UI: the render must always use the headless one."""
    monkeypatch.setenv("RAYLIB_BACKEND", "comma")
    rch._use_headless_raylib()
    assert os.environ["RAYLIB_BACKEND"] == "headless"
    monkeypatch.delenv("RAYLIB_BACKEND")
    rch._use_headless_raylib()
    assert os.environ["RAYLIB_BACKEND"] == "headless"


def test_imports_no_ui_modules(monkeypatch):
    """application.py reads RECORD/BIG/OFFSCREEN at import and hooks must be
    registered before ui_state loads, so selecting the backend must not import
    any UI module (or raylib_nb itself, which reads RAYLIB_BACKEND at import)."""
    before = set(sys.modules)
    rch._use_headless_raylib()
    new = set(sys.modules) - before
    assert not {m for m in new if "ui" in m.split(".") or m.startswith("raylib")}


# --- frame read-back -----------------------------------------------------

class FakeGuiApp:
    def __init__(self, screen, frame=0):
        self._screen = screen
        self.frame = frame

    def screen_frame(self):
        return self._screen


class _GuiAppModule(types.ModuleType):
    """openpilot.system.ui.lib.application with a settable .app as gui_app."""
    app = None

    def __getattr__(self, name):
        if name == "gui_app":
            return self.app
        raise AttributeError(name)


@pytest.fixture
def fake_gui(monkeypatch):
    for name in ("openpilot", "openpilot.system", "openpilot.system.ui", "openpilot.system.ui.lib"):
        m = types.ModuleType(name)
        m.__path__ = []
        monkeypatch.setitem(sys.modules, name, m)
    mod = _GuiAppModule("openpilot.system.ui.lib.application")
    monkeypatch.setitem(sys.modules, "openpilot.system.ui.lib.application", mod)
    return mod


def _bottom_up_screen():
    """3x2 RGBA framebuffer, rows bottom-up: row 0 (bottom) is blue, row 2 (top) is red."""
    scr = np.zeros((3, 2, 4), dtype=np.uint8)
    scr[0] = (0, 0, 255, 255)
    scr[1] = (0, 255, 0, 255)
    scr[2] = (255, 0, 0, 255)
    return scr


def test_frame_image_is_top_down_rgb(fake_gui):
    fake_gui.app = FakeGuiApp(_bottom_up_screen())
    img = rch._current_frame_image()
    assert img.mode == "RGB" and img.size == (2, 3)  # PIL size is (w, h)
    assert img.getpixel((0, 0)) == (255, 0, 0)       # top row is the red one
    assert img.getpixel((0, 2)) == (0, 0, 255)       # bottom row is the blue one


def test_frame_image_is_a_copy(fake_gui):
    """The framebuffer view is overwritten by the next frame."""
    scr = _bottom_up_screen()
    fake_gui.app = FakeGuiApp(scr)
    img = rch._current_frame_image()
    scr[:] = 0
    assert img.getpixel((0, 0)) == (255, 0, 0)


def test_screenshot_hook_waits_for_target_frame_then_writes_png_once(fake_gui, tmp_path):
    from PIL import Image
    out, status = tmp_path / "shot.png", tmp_path / "status.json"
    app = FakeGuiApp(_bottom_up_screen(), frame=3)
    fake_gui.app = app
    hook = rch._make_screenshot_hook(str(out), str(status), target_idx=5)

    hook(None)
    assert not out.exists() and not status.exists()

    app.frame = 5
    hook(None)
    assert Image.open(out).getpixel((0, 0)) == (255, 0, 0)
    assert json.loads(status.read_text()) == {"status": "complete", "output": str(out)}

    out.unlink()
    app.frame = 6
    hook(None)
    assert not out.exists()  # captured once only


def test_progress_hook_writes_preview_and_status(fake_gui, tmp_path):
    from PIL import Image
    status, preview = tmp_path / "status.json", tmp_path / "preview.jpg"
    scr = np.zeros((480, 960, 4), dtype=np.uint8)
    scr[..., 3] = 255
    app = FakeGuiApp(scr, frame=40)
    fake_gui.app = app
    hook = rch._make_progress_hook(str(status), 60, str(preview))

    hook(None)  # frame 40: a preview frame and a status second
    assert Image.open(preview).size == (960, 480)
    st = json.loads(status.read_text())
    assert st["status"] == "rendering" and st["phase"] == "recording"
    assert st["elapsed_sec"] == 2.0 and st["total_sec"] == 60

    preview.unlink()
    status.unlink()
    app.frame = 41
    hook(None)
    assert not preview.exists() and not status.exists()


def test_progress_hook_survives_a_bad_frame(fake_gui, tmp_path, capsys):
    """A failed preview must not stop the status updates or kill the render."""
    status = tmp_path / "status.json"
    fake_gui.app = FakeGuiApp(np.zeros((2, 2), dtype=np.uint8), frame=20)  # no channels
    rch._make_progress_hook(str(status), 60, str(tmp_path / "preview.jpg"))(None)
    assert json.loads(status.read_text())["status"] == "rendering"


def test_no_pyray_or_render_texture_left():
    """v1.0 has no pyray and no render texture."""
    from pathlib import Path
    src = Path(rch.__file__).read_text()
    assert "import pyray" not in src
    assert "_render_texture" not in src
    assert "onroad_exp_button" not in src
