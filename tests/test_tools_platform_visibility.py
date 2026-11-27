"""macOS keeps offering the tab tools to the model (the Linux hiding must not change macOS)."""

from jarvis.tools import Toolbox


def test_macos_still_offers_the_chrome_tab_tools(runner):
    schemas = Toolbox(runner=runner, dry_run=True).schemas()
    offered = {s.get("function", {}).get("name") or s.get("name") for s in schemas}
    assert {"chrome_tab", "list_tabs", "switch_tab"} <= offered
