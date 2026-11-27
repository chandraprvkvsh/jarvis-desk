import pytest

from jarvis.router import route


@pytest.mark.parametrize(
    "said,tool,args",
    [
        ("Open Chrome.", "open_app", {"name": "Google Chrome"}),
        ("open the Gmail", "open_url", {"url": "https://mail.google.com/"}),
        ("Please launch Slack app", "open_app", {"name": "Slack"}),
        ("open github.com", "open_url", {"url": "https://github.com"}),
        ("Could you open youtube?", "open_url", {"url": "https://www.youtube.com/"}),
        ("switch to the Jira tab", "switch_tab", {"query": "jira"}),
        ("go to my inbox tab", "switch_tab", {"query": "inbox"}),
    ],
)
def test_routes(said, tool, args):
    r = route(said)
    assert r is not None and (r.tool, r.args) == (tool, args)


@pytest.mark.parametrize("said", ["", "   ", "write a mail to bob about lunch", "open the pod bay doors",
                                  "what is the weather"])
def test_falls_through_to_llm(said):
    assert route(said) is None


def test_site_switch_has_open_fallback():
    r = route("go to gmail")
    assert r.tool == "switch_tab" and r.fallback.tool == "open_url"
    assert r.fallback.args == {"url": "https://mail.google.com/"}


def test_switch_to_an_app_brings_the_app_forward_but_a_tab_stays_a_tab():
    assert route("switch to chrome").tool == "open_app"
    assert route("switch to the chrome tab") is None  # a tab called "chrome", not the app: left to the model
