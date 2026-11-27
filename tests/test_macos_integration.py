"""Checks that touch the real macOS toolchain. Skipped elsewhere. They never launch or control apps."""

import shutil
import subprocess
import sys

import pytest

from jarvis import tools

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("osacompile"), reason="needs macOS osacompile"
)


@pytest.mark.parametrize("script", [tools._ACTIVATE_TAB, tools._LIST_TABS, tools._FOCUS_URL],
    ids=["activate_tab", "list_tabs", "focus_url"],)
def test_applescript_compiles(script, tmp_path):
    out = tmp_path / "s.scpt"
    cp = subprocess.run(["osacompile", "-e", script, "-o", str(out)], capture_output=True, text=True, timeout=30)
    assert cp.returncode == 0, cp.stderr
    assert out.exists()


def test_open_binary_rejects_unknown_app_cleanly():
    res = tools.Toolbox().open_app("jarvis-definitely-not-an-app")
    assert not res.ok  # real `open -a` fails with a nonzero exit; no crash, no hang


def test_tab_scripts_do_not_launch_chrome_when_it_is_closed():
    """Run the real scripts only when Chrome is NOT running: they must answer without starting it."""
    if subprocess.run(["pgrep", "-x", "Google Chrome"], capture_output=True).returncode == 0:
        pytest.skip("Chrome is running; this check needs it closed")
    tb = tools.Toolbox()
    assert tb.list_tabs().text == "no tabs"
    assert not tb.switch_tab("anything").ok
    assert tb._focus_existing("https://github.com/") is False
    assert subprocess.run(["pgrep", "-x", "Google Chrome"], capture_output=True).returncode != 0
