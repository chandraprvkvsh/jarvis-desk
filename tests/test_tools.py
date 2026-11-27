from urllib.parse import parse_qs, urlparse

import pytest

from jarvis.tools import Toolbox


def test_open_app_uses_fixed_argv(runner):
    res = Toolbox(runner).open_app("Google Chrome")
    assert res.ok and runner.calls == [["open", "-a", "Google Chrome"]]


@pytest.mark.parametrize("bad", ["", "x; rm -rf /", "a" * 65, "$(whoami)", "Notes\nTerminal"])
def test_open_app_rejects_bad_names(runner, bad):
    assert not Toolbox(runner).open_app(bad).ok and runner.calls == []


@pytest.mark.parametrize("bad", ["file:///etc/passwd", "javascript:alert(1)", "ftp://x.example", "notaurl", ""])
def test_open_url_only_http(runner, bad):
    assert not Toolbox(runner).open_url(bad).ok and runner.calls == []


def test_switch_tab_passes_query_as_argv_not_script_text(runner):
    runner.stdout = "ok:Jira Board\n"
    evil = 'x" & (do shell script "touch /tmp/pwned") & "'
    res = Toolbox(runner).switch_tab(evil)
    argv = runner.calls[0]
    assert argv[0] == "osascript" and argv[-1] == evil and argv[-2] == "--"
    assert evil not in argv[2]  # script text is the fixed template
    assert res.ok and res.untrusted


def test_switch_tab_not_found(runner):
    runner.stdout = "not found\n"
    assert not Toolbox(runner).switch_tab("zzz").ok


def test_list_tabs_marks_untrusted_and_caps(runner):
    runner.stdout = "\n".join(f"tab {i}" for i in range(80)) + "\n"
    res = Toolbox(runner).list_tabs()
    assert res.untrusted and len(res.text.splitlines()) == 50


def test_command_failure_reports_stderr(runner):
    runner.returncode, runner.stderr = 1, "Unable to find application"
    res = Toolbox(runner).open_app("Nope")
    assert not res.ok and "Unable" in res.text


def test_draft_email_builds_compose_url_and_never_sends(runner):
    res = Toolbox(runner).draft_email("bob@example.com", "Lunch & learn", "Hi Bob,\nnoon?")
    argv = runner.calls[0]
    assert res.ok and argv[:3] == ["open", "-a", "Google Chrome"]
    q = parse_qs(urlparse(argv[3]).query)
    assert urlparse(argv[3]).netloc == "mail.google.com"
    assert q["to"] == ["bob@example.com"] and q["su"] == ["Lunch & learn"] and q["body"] == ["Hi Bob,\nnoon?"]
    assert "not sent" in res.text


def test_draft_email_rejects_bad_recipient(runner):
    assert not Toolbox(runner).draft_email("bob@example.net,evil@example.org", "s", "b").ok
    assert runner.calls == []


def test_dry_run_executes_nothing(runner):
    tb = Toolbox(runner, dry_run=True)
    assert tb.open_app("Notes").ok and tb.switch_tab("x").ok and tb.list_tabs().ok
    assert runner.calls == []


def test_schemas_are_valid_function_tools():
    for s in Toolbox().schemas():
        assert s["type"] == "function" and s["function"]["parameters"]["type"] == "object"


def test_draft_email_with_only_a_name_leaves_recipient_blank(runner):
    res = Toolbox(runner).draft_email("Bob", "Lunch", "Free tomorrow?")
    q = parse_qs(urlparse(runner.calls[0][3]).query, keep_blank_values=True)
    assert res.ok and q["to"] == [""] and "left blank" in res.text and "Bob" in res.text


@pytest.mark.parametrize("bad", [
    "a@b", "bob@example.net evil@example.org", "bob@example.net;evil@example.org", "@example.net",
])
def test_draft_email_still_rejects_malformed_addresses(runner, bad):
    assert not Toolbox(runner).draft_email(bad, "s", "b").ok and runner.calls == []


def test_the_focus_script_matches_the_host_at_the_start_of_the_url_only():
    """A page can put '://mail.google.com/' in its own query; only a URL that STARTS with the site counts."""
    from jarvis.tools import _FOCUS_URL

    assert '("://" & wantText' not in _FOCUS_URL and "u contains" not in _FOCUS_URL
    for start in ('u starts with ("https://" & wantText & "/")', 'u starts with ("http://" & wantText & "/")',
                  'u is ("https://" & wantText)'):
        assert start in _FOCUS_URL


def test_every_applescript_snippet_still_compiles(tmp_path):
    import shutil
    import subprocess

    from jarvis.tools import _ACTIVATE_TAB, _FOCUS_URL, _LIST_TABS

    if shutil.which("osacompile") is None:
        import pytest

        pytest.skip("needs macOS osacompile")
    for name, src in (("focus", _FOCUS_URL), ("activate", _ACTIVATE_TAB), ("list", _LIST_TABS)):
        out = str(tmp_path / f"{name}.scpt")
        r = subprocess.run(["osacompile", "-o", out, "-e", src], capture_output=True, text=True)
        assert r.returncode == 0, (name, r.stderr)


def test_clean_removes_bidi_overrides_zero_width_and_line_separators_but_keeps_a_newline():
    from jarvis.tools import clean

    out = clean("a\u202eb\u2066c\u200bd\u2028e\u2029f\ng\x1b[31mh")
    assert out == "abcdef\ng[31mh"  # the ESC byte is gone, the newline stays
