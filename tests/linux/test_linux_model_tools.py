"""On Linux the model is only offered tools that can work there; calling an unavailable one is refused as unknown."""

from jarvis.agent import Agent
from jarvis.tools import Toolbox

UNAVAILABLE_ON_LINUX = {
    "chrome_tab", "list_tabs", "switch_tab", "tab_nav", "terminal_key", "new_terminal_window",
    "terminal_sessions", "tell_agent", "focus_session",
}


def _names(schemas):
    return {s.get("function", {}).get("name") or s.get("name") for s in schemas}


def test_unavailable_tools_are_not_offered_to_the_model(runner):
    offered = _names(Toolbox(runner=runner, dry_run=True).schemas())
    assert offered, "the model must still be offered the tools that work"
    assert not (offered & UNAVAILABLE_ON_LINUX), sorted(offered & UNAVAILABLE_ON_LINUX)
    assert {"open_app", "open_url", "set_volume"} <= offered


def test_a_model_call_to_an_unavailable_tool_is_refused_as_unknown(runner):
    agent = Agent(None, Toolbox(runner=runner, dry_run=True), confirm=lambda _: False)
    for name in sorted(UNAVAILABLE_ON_LINUX):
        r = agent._call(name, "{}", [], from_llm=True)
        assert not r.ok and r.text.startswith("unknown tool"), (name, r.text)
