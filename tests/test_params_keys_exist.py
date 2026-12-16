"""Every openpilot param COD reads or writes must be a registered key of the target tree.

A dead key is silent on the device: v1.0 deleted ExperimentalMode and the toggle
just stopped doing anything.
"""

import os
import re
from pathlib import Path

import pytest

from handlers import params as params_handlers

TREE = Path(os.getenv("OPENPILOT_TREE", "/home/oxygen/catpilot-dev/catpilot"))
KEYS_H = TREE / "openpilot/common/params_keys.h"
SOURCES = sorted(p for p in Path(__file__).resolve().parent.parent.glob("*.py")) + \
    sorted(Path(__file__).resolve().parent.parent.glob("handlers/*.py"))

# plugin params live under /data/plugins-runtime, not in openpilot's params
PLUGIN_KEYS = {k for k, _ in params_handlers._PLUGIN_TOGGLE_PARAMS.items()}
# COD-owned (not params) and catpilot-written mirrors that params_keys.h does not list
EXEMPT = PLUGIN_KEYS | set(params_handlers.COD_SETTING_TOGGLES) | {"IsOnroad"}


@pytest.mark.skipif(not KEYS_H.is_file(), reason="openpilot tree not available")
def test_toggle_and_param_keys_are_registered():
    registered = set(re.findall(r'\{"(\w+)",\s*\{', KEYS_H.read_text()))
    used = set(params_handlers.TOGGLE_PARAMS) | set(params_handlers.PARAMS)
    assert not ((used - EXEMPT) - registered), (used - EXEMPT) - registered


@pytest.mark.skipif(not KEYS_H.is_file(), reason="openpilot tree not available")
def test_literal_param_names_in_sources_are_registered():
    registered = set(re.findall(r'\{"(\w+)",\s*\{', KEYS_H.read_text()))
    call = re.compile(r'(?:read_param|write_param)\(\s*["\'](\w+)["\']')
    found = {m for p in SOURCES for m in call.findall(p.read_text())}
    assert found, "pattern found no param calls"
    assert not ((found - EXEMPT - {"PluginRepoUrl"}) - registered), (found - EXEMPT) - registered
