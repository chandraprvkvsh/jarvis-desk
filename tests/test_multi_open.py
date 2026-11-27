import json

import pytest

from jarvis import tools
from jarvis.agent import Agent
from jarvis.router import route_all
from jarvis.tools import Toolbox, get_sites


def kinds(said):
    r = route_all(said)
    return None if r is None else [(x.tool, next(iter(x.args.values()))) for x in r]


def test_comma_and_and_lists():
    assert kinds("Open Gmail, LinkedIn and GitHub.") == [
        ("open_url", "https://mail.google.com/"),
        ("open_url", "https://www.linkedin.com/"),
        ("open_url", "https://github.com/"),
    ]


def test_commaless_run_of_sites_is_split():  # speech-to-text often drops commas
    r = kinds("open gmail linkedin and google calendar")
    assert [u for _, u in r] == ["https://mail.google.com/", "https://www.linkedin.com/", "https://calendar.google.com/"]


def test_mixed_app_and_site_and_tab_steps():
    assert kinds("open slack and gmail") == [("open_app", "Slack"), ("open_url", "https://mail.google.com/")]
    assert kinds("open slack and then switch to my jira tab") == [("open_app", "Slack"), ("switch_tab", "jira")]


def test_stt_spellings():
    assert [u for _, u in kinds("open linked in and git hub")] == ["https://www.linkedin.com/", "https://github.com/"]


@pytest.mark.parametrize(
    "said",
    ["open gmail linkedin foo", "write a mail to bob and alice", "what is the weather and open gmail",
     "open gmail and my jira board", "open a, b, c, d, e, f, g"],
)
def test_all_or_nothing(said):
    assert route_all(said) is None  # partly understood sentences go to the LLM whole


def test_user_sites_file_overrides_and_skips_bad_entries(tmp_path):
    f = tmp_path / "sites.json"
    f.write_text(json.dumps({"Jira": "https://acme.atlassian.net/jira", "gmail": "https://mail.example/",
                             "bad": "file:///etc/passwd", "": "https://x.example", "n": 5}))
    s = get_sites(f)
    assert s["jira"] == "https://acme.atlassian.net/jira" and s["gmail"] == "https://mail.example/"
    assert "bad" not in s and "n" not in s and "" not in s and "linkedin" in s


def test_sites_file_missing_or_garbage_is_ignored(tmp_path):
    assert get_sites(tmp_path / "nope.json") == tools.BUILTIN_SITES
    g = tmp_path / "g.json"
    g.write_text("{not json")
    assert get_sites(g) == tools.BUILTIN_SITES


def test_user_site_is_routable(tmp_path, monkeypatch):
    f = tmp_path / "sites.json"
    f.write_text(json.dumps({"jira": "https://acme.atlassian.net/jira"}))
    monkeypatch.setattr(tools, "SITES_FILE", f)
    assert kinds("open gmail and jira") == [("open_url", "https://mail.google.com/"),
                                            ("open_url", "https://acme.atlassian.net/jira")]


# --- open_url focuses an existing tab instead of duplicating it -------------------------------------------------
class ScriptRunner:
    def __init__(self, focus_answer="none"):
        self.calls, self.focus_answer = [], focus_answer

    def __call__(self, argv):
        import subprocess
        self.calls.append(argv)
        out = self.focus_answer if argv[0] == "osascript" else ""
        return subprocess.CompletedProcess(argv, 0, out, "")


def test_open_url_focuses_existing_tab_and_does_not_open_a_duplicate():
    r = ScriptRunner("ok")
    res = Toolbox(r).open_url("https://mail.google.com/")
    assert res.ok and "existing tab" in res.text
    assert [c[0] for c in r.calls] == ["osascript"]
    assert r.calls[0][-2:] == ["mail.google.com", "host"]  # root URL -> match the host


def test_open_url_with_a_path_matches_by_prefix():
    r = ScriptRunner("ok")
    Toolbox(r).open_url("https://github.com/example-org/example-repo#readme")
    assert r.calls[0][-2:] == ["https://github.com/example-org/example-repo", "prefix"]


def test_open_url_opens_when_no_tab_exists():
    r = ScriptRunner("none")
    assert Toolbox(r).open_url("https://www.linkedin.com/").ok
    assert [c[0] for c in r.calls] == ["osascript", "open"]


def test_open_url_still_opens_if_the_tab_check_fails():  # e.g. Automation permission denied
    import subprocess

    def runner(argv):
        if argv[0] == "osascript":
            raise subprocess.TimeoutExpired(argv, 15)
        return subprocess.CompletedProcess(argv, 0, "", "")

    assert Toolbox(runner).open_url("https://github.com/").ok


def test_agent_runs_every_step_and_reports_failure(cfg, runner):
    res = Agent(None, Toolbox(runner)).handle("open gmail, linkedin and github")
    assert res.ok and len(res.calls) == 3
    runner.returncode, runner.stderr = 1, "boom"
    assert not Agent(None, Toolbox(runner)).handle("open slack and gmail").ok
