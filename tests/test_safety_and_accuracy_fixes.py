# ruff: noqa: E501
"""Regression tests for safety and documentation-accuracy fixes."""

import json
import time

import pytest

np = pytest.importorskip("numpy")

from functools import partial as _partial  # noqa: E402

from jarvis import stt  # noqa: E402
from jarvis.agent import DRAFT_ONLY_REPLY, MAX_CALLS_PER_STEP, NOTHING_SENT_REPLY, Agent, truthful_reply  # noqa: E402
from jarvis.feedback import ActivityLog, Feedback, speakable_text  # noqa: E402
from jarvis.handsfree import HandsFree, redact, split_wake  # noqa: E402

HandsFree = _partial(HandsFree, wake="computer")  # scripts say "Computer, ..."
from jarvis.llm import LLMClient  # noqa: E402
from jarvis.router import route_all  # noqa: E402
from jarvis.tools import HELP_TEXT, Toolbox, check_url  # noqa: E402
from jarvis.typers import DryTyper  # noqa: E402
from jarvis.vocab import MAX_ENTRIES, command_vocabulary  # noqa: E402


def routed(said, apps=None):
    from jarvis import router

    router.installed_apps = lambda *a, **k: apps or {}
    r = route_all(said)
    return None if r is None else [(x.tool, next(iter(x.args.values()), None)) for x in r]


# ===== 1. a failed step stops the rest ===============================================================================
class Runner:
    def __init__(self, fail_osascript_with=""):
        self.calls, self.out = [], fail_osascript_with

    def __call__(self, argv):
        import subprocess

        self.calls.append(argv)
        out = ""
        if argv[0] == "osascript":
            out = self.out if "--" in argv else "ok"  # tab switches take a query after "--"; the other scripts answer "ok"
        return subprocess.CompletedProcess(argv, 0, out, "")


def test_a_failed_step_prevents_the_later_steps_from_running():
    r = Runner("not found\n")  # no tab matches "jira"
    res = Agent(None, Toolbox(r, frontmost=lambda: "com.google.Chrome")).handle("switch to the jira tab and close this tab")
    assert not res.ok and res.text.startswith("Stopped at step 1 of 2 (1 not run)") and "\n" not in res.text
    assert res.spoken == "A step failed, so I stopped."
    assert res.calls == ['switch_tab({"query": "jira"})']  # close_tab never ran: it would have closed the user's own tab
    assert not any("close active tab" in " ".join(c) for c in r.calls)


def test_all_steps_run_when_each_succeeds():
    r = Runner("ok:Jira Board\n")
    res = Agent(None, Toolbox(r, frontmost=lambda: "com.google.Chrome")).handle("switch to the jira tab and reload")
    assert res.ok and len(res.calls) == 2 and "Stopped" not in res.text


@pytest.mark.parametrize("said", ["go to hell then close this tab", "take me to church", "pull up a chair", "focus on the road",
                                  "go to the store and open notes", "go to sleep"])
def test_switch_does_not_guess_a_tab_from_ordinary_words(said):
    assert routed(said) is None


def test_switch_still_handles_known_sites_apps_domains_and_the_word_tab():
    assert routed("go to gmail") == [("switch_tab", "gmail")]
    assert routed("switch to the jira tab") == [("switch_tab", "jira")]
    assert routed("go to github.com") == [("switch_tab", "github.com")]
    assert routed("switch to slack", {"slack": "Slack"}) == [("open_app", "Slack")]


# ===== 2. redaction comes from the words, not from what the model did =====================================================
@pytest.mark.parametrize("cmd", ["send an email to bob@example.com saying the wire password is hunter2", "write a note to my doctor",
                                 "what is my pin", "draft a message about my diagnosis", "tell him my secret",
                                 "delete my passwords", "enter my passcodes", "emailing bob", "texting bob", "sending it now"])
def test_anything_the_router_does_not_understand_is_logged_only_as_a_placeholder(cmd):
    assert redact(cmd) == "[model command]"  # free-form speech can contain anything; no keyword list to over/under-match


@pytest.mark.parametrize("cmd,expected", [
    ("open mail", "open_app Mail"), ("open messages", "open_app Messages"), ("open gmail and linkedin", "open_url mail.google.com; open_url www.linkedin.com"),
    ("volume down", "volume_step"), ("new tab", "tab_nav"), ("open downloads", "open_folder downloads"),
    ("switch to the bank tab", "switch_tab")])  # fmt: skip
def test_commands_the_router_handles_are_logged_as_what_they_did_not_as_words(cmd, expected):
    assert redact(cmd, ) == expected


@pytest.mark.parametrize("cmd,leaks", [("open mybank.com/account/12345", "12345"), ("open x.io/password/hunter2", "hunter2"),
                                      ("open foo.com/ssn/123-45-6789 and gmail", "123-45")])
def test_a_url_is_logged_by_host_only_never_its_path(cmd, leaks):
    out = redact(cmd)
    assert leaks not in out and "open_url" in out and "/" not in out


def test_the_log_line_is_bounded():
    assert len(redact("open gmail " + "and github " * 1000)) <= 120


def test_with_the_model_unreachable_the_raw_email_text_still_never_reaches_the_log(tmp_path, runner):
    class STT:
        def transcribe_samples(self, _):
            return "Computer, send an email to bob@example.com saying the wire password is hunter2."

    ctl = HandsFree(STT(), Agent(None, Toolbox(runner)), DryTyper(out=lambda s: None), Feedback(enabled=False),
                    ActivityLog(tmp_path / "l.jsonl"), frontmost=lambda: "com.apple.TextEdit")  # fmt: skip
    ctl.on_utterance(np.zeros(4, dtype="float32"))
    text = (tmp_path / "l.jsonl").read_text()
    assert "hunter2" not in text and "bob@example.com" not in text and "[model command]" in text
    assert json.loads(text.splitlines()[-1])["calls"] == []  # the old redaction depended on a draft_email call


# ===== 3. wake-word near-misses need a pause ==================================================================================
@pytest.mark.parametrize("text", ["Computers can do many things", "Computers make mistakes", "Computed new values",
                                  "commuter start the car", "Hey computers open terminal", "Computes things quickly"])
def test_near_misses_without_a_pause_are_just_talk(text):
    assert split_wake(text, "computer")[0] is False


@pytest.mark.parametrize("text", ["Computers, open gmail", "Commuter. Volume down.", "compute her, new tab", "Computed: open gmail"])
def test_near_misses_with_a_clear_pause_still_wake(text):
    assert split_wake(text, "computer")[0] is True


def test_the_exact_wake_word_still_works_without_a_pause_when_a_command_verb_follows():
    assert split_wake("computer open gmail", "computer")[0] is True
    assert split_wake("Computer help", "computer")[0] is True


# ===== 4. fuzzy matching cannot reach sensitive apps ======================================================================
SENSITIVE = {"terminal": "Terminal", "iterm": "iTerm", "script editor": "Script Editor", "automator": "Automator",
             "shortcuts": "Shortcuts", "passwords": "Passwords", "system settings": "System Settings",
             "activity monitor": "Activity Monitor", "console": "Console", "disk utility": "Disk Utility",
             "clock": "Clock", "preview": "Preview", "contacts": "Contacts", "weather": "Weather"}


@pytest.mark.parametrize("said", ["open item", "open term", "open iter", "open germinal", "open terminl", "open lock",
                                  "open review", "open leather", "open scripts editor", "open automater",
                                  "open activity moniter", "open short cuts", "open password", "open disc utility",
                                  "open alacrity", "open dockr", "open warpp", "open scren sharing"])
def test_near_misses_never_launch_an_app(said):
    assert routed(said, SENSITIVE) is None


@pytest.mark.parametrize("said,app", [("open terminal", "Terminal"), ("open terminals", "Terminal"), ("open script editor", "Script Editor"),
                                      ("open passwords", "Passwords"), ("open clock", "Clock"), ("open weather", "Weather")])
def test_exact_and_plural_names_still_open_even_sensitive_apps(said, app):
    assert routed(said, SENSITIVE) == [("open_app", app)]


def test_fuzzy_needs_five_letters_the_same_first_letter_and_a_close_match():
    apps = {"spotify": "Spotify", "telegram": "Telegram", "calendar": "Calendar", "slack": "Slack"}
    assert routed("open spotifi", apps) == [("open_app", "Spotify")]  # one-letter typo in a 7-letter name
    assert routed("open xpotify", apps) is None  # different first letter
    assert routed("open slak", apps) is None  # 4 letters: too short to guess
    assert routed("open spotxxx", apps) is None  # not close enough


# ===== 5. truncated tool calls keep the conversation valid =================================================================
def test_dropped_tool_calls_keep_the_assistant_message_and_replies_in_step(cfg, fake_llm, runner):
    calls = [{"id": f"c{i}", "type": "function", "function": {"name": "list_tabs", "arguments": "{}"}} for i in range(12)]
    fake_llm.replies = [{"role": "assistant", "content": None, "tool_calls": calls}, {"role": "assistant", "content": "ok"}]
    runner.stdout = "a\n"
    Agent(LLMClient(cfg), Toolbox(runner)).handle("show me everything possible right now")
    second = fake_llm.requests[1]["messages"]
    assistant = next(m for m in second if m["role"] == "assistant")
    tool_msgs = [m for m in second if m["role"] == "tool"]
    assert len(assistant["tool_calls"]) == len(tool_msgs) == MAX_CALLS_PER_STEP  # a strict server rejects a mismatch


def test_the_user_is_told_when_actions_were_dropped(cfg, fake_llm, runner):
    calls = [{"id": f"c{i}", "type": "function", "function": {"name": "open_app", "arguments": '{"name": "Notes"}'}} for i in range(12)]
    fake_llm.replies = [{"role": "assistant", "content": None, "tool_calls": calls}]
    res = Agent(LLMClient(cfg), Toolbox(runner)).handle("go wild with every app imaginable")
    assert f"only the first {MAX_CALLS_PER_STEP}" in res.text


# ===== 6. nothing is ever "sent", however the model words it ================================================================
@pytest.mark.parametrize("reply", ["I've sent the email to Bob.", "I emailed Bob.", "It has been dispatched.", "Your message has gone out.",
                                   "Delivered!", "Mailed it."])
def test_a_claim_of_sending_is_replaced_even_with_no_tool_call(reply):
    assert truthful_reply(reply, drafted=False, utterance="send an email to bob") == NOTHING_SENT_REPLY
    assert truthful_reply(reply, drafted=True, utterance="send an email to bob") == DRAFT_ONLY_REPLY


@pytest.mark.parametrize("reply", ["It has not been sent yet.", "The draft is unsent; press Send.", "I haven't sent anything.",
                                   "Nothing was sent."])
def test_negated_mentions_are_not_claims(reply):
    assert truthful_reply(reply, drafted=True, utterance="send an email") == reply


def test_a_question_about_old_mail_is_not_rewritten():
    assert truthful_reply("The message was sent by Alice yesterday.", False, "what happened with the message") == \
        "The message was sent by Alice yesterday."


def test_one_negation_does_not_hide_a_separate_claim():
    r = truthful_reply("Done. I sent it. (Drafts are not sent automatically.)", drafted=True, utterance="send it")
    assert r == DRAFT_ONLY_REPLY


# ===== 7. a partial model cache is repaired ======================================================================================
def test_a_snapshot_folder_missing_its_weights_is_downloaded_again(monkeypatch, tmp_path):
    import sys
    import types

    hub = types.ModuleType("huggingface_hub")
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    (tmp_path / "config.json").write_text("{}")  # interrupted download: no model.safetensors
    calls = []

    def fake(repo, revision=None, local_files_only=False, allow_patterns=None):
        calls.append(local_files_only)
        if not local_files_only:
            (tmp_path / "model.safetensors").write_text("w")
        return str(tmp_path)

    monkeypatch.setattr(hub, "snapshot_download", fake, raising=False)
    assert stt.resolve_model("mlx-community/parakeet-tdt-0.6b-v2") == str(tmp_path)
    assert calls == [True, False] and (tmp_path / "model.safetensors").exists()


# ===== 8. a verb glued to a domain ============================================================================================
@pytest.mark.parametrize("said,url", [("openai.com", "https://openai.com"), ("OpenGithub.com", "https://github.com"),
                                      ("opengoogle.com", "https://google.com"), ("open github.com", "https://github.com")])
def test_glued_verbs_are_split_only_before_a_known_name(said, url):
    assert routed(said) == [("open_url", url)]


# ===== 9. smaller issues ==========================================================================================================
@pytest.mark.parametrize("bad", [np.float32(1.0), np.array(1.0), 5, iter([1, 2])])
def test_show_heard_survives_odd_sample_types(bad, tmp_path, runner):
    class STT:
        def transcribe_samples(self, _):
            return "just talking"

    ctl = HandsFree(STT(), Agent(None, Toolbox(runner)), DryTyper(out=lambda s: None), Feedback(enabled=False),
                    ActivityLog(tmp_path / "l.jsonl"), show_heard=True)  # fmt: skip
    assert ctl.on_utterance(bad).kind == "ignored"


def test_the_help_text_fits_what_speak_will_read_and_is_not_cut():
    assert len(HELP_TEXT) <= 160 and speakable_text(HELP_TEXT) == HELP_TEXT


def test_the_vocabulary_cap_can_never_drop_the_wake_word_or_command_words():
    sites = {f"site{i:03d}": "https://x/" for i in range(500)}
    v = command_vocabulary("computer", sites)
    assert len(v) <= MAX_ENTRIES
    for w in ("computer", "Computer", "Type", "type", "Volume", "tab", "Mute", "Unmute"):
        assert w in v


@pytest.mark.parametrize("url", ["http://2852039166/", "http://0xa9.0xfe.0xa9.0xfe/", "http://0xa9fea9fe/", "http://[::ffff:169.254.169.254]/",
                                 "http://metadata.google.internal./", "http://169.254.169.254/latest", "http://[::ffff:a9fe:a9fe]/"])
def test_metadata_addresses_are_blocked_in_every_spelling(url):
    with pytest.raises(ValueError):
        check_url(url)


@pytest.mark.parametrize("url", ["https://example.com/", "http://localhost:3000/", "http://127.0.0.1:8080/", "http://10.0.0.5/", "https://[2001:db8::1]/"])
def test_ordinary_and_local_development_urls_are_still_allowed(url):
    assert check_url(url) == url


@pytest.mark.parametrize("bad", ["[[" * 100_000, "a." * 100_000, "\x00" * 50_000 + "hi", "-" * 100_000])
def test_speakable_text_does_bounded_work(bad):
    t = time.perf_counter()
    out = speakable_text(bad)
    assert time.perf_counter() - t < 1.0 and "\x00" not in out and len(out) <= 160


# ===== found by mutation testing: the mic must stay muted for as long as `say` is actually running ===========================
def test_the_mic_stays_muted_across_many_checks_while_say_is_still_running():
    class Proc:
        running = True

        def poll(self):
            return None if self.running else 0

    proc, now = Proc(), [0.0]
    fb = Feedback(speak=True, popen=lambda argv, **k: proc, clock=lambda: now[0])
    fb.say("a very long reply that takes a while to be spoken aloud by the system voice")
    for t in (1.0, 5.0, 30.0, 60.0, 600.0):  # far past any estimate and far past the short grace period
        now[0] = t
        assert fb.muted(), f"unmuted at t={t} although say is still running"
    proc.running = False
    now[0] = 601.0
    assert fb.muted()  # short grace period after it ends
    now[0] = 602.0
    assert not fb.muted()


# ===== found by mutation testing: all-or-nothing must hold even if one name in a run cannot be resolved =====================
def test_if_one_name_in_a_comma_less_run_cannot_be_resolved_nothing_is_routed(monkeypatch):
    from jarvis import router

    real = router.route

    def flaky(utterance, sites=None, apps=None):
        return None if utterance == "open linkedin" else real(utterance, sites, apps)

    monkeypatch.setattr(router, "route", flaky)
    assert router.route_all("open gmail linkedin and github") is None  # not [gmail, github] with linkedin silently dropped


# ############################ CYCLE 2: regressions and holes found in the cycle-1 fixes ############################
# ===== wake word: non-word mishearings behave like the exact word; real words need a pause ===============================
@pytest.mark.parametrize("text", ["Compute her open gmail", "compute er new tab", "Computor open gmail", "Hey compuer volume down"])
def test_mishearings_that_are_not_words_wake_with_a_command_verb_and_no_pause(text):
    assert split_wake(text, "computer")[0] is True


@pytest.mark.parametrize("text", ["Computers open gmail", "Hey commuter open gmail", "Commuter start the car",
                                  "Computers can do many things"])
def test_real_words_still_need_a_pause(text):
    assert split_wake(text, "computer")[0] is False


@pytest.mark.parametrize("text", ["Computers, open gmail", "Hey commuter, open gmail", "Commuter. Volume down."])
def test_real_words_with_a_pause_wake(text):
    assert split_wake(text, "computer")[0] is True


# ===== metadata addresses in every spelling a browser accepts =============================================================
@pytest.mark.parametrize("url", [
    "http://0251.0376.0251.0376/", "http://025177524776/", "http://169.254.169.%32%35%34/", "http://169。254。169。254/",
    "http://169．254．169．254/", "http://[fd00:ec2::254]/", "http://[FD00:EC2::254]/", "http://0xa9.0xfe.0xa9.0xfe/",
    "http://08.0.0.1/", "http://0xa9fe.0xa9fe/", "http://169.254.43518/", "http://METADATA.GOOGLE.INTERNAL/",
    "http://%6d%65%74%61%64%61%74%61/"])  # fmt: skip
def test_every_spelling_of_a_metadata_address_is_refused(url):
    with pytest.raises(ValueError):
        check_url(url)


@pytest.mark.parametrize("url", ["https://example.com/", "http://localhost:3000/", "http://127.0.0.1/", "http://[::1]/",
                                 "http://10.0.0.5/", "http://192.168.1.1/", "https://[2001:db8::1]/", "https://face.bad/",
                                 "https://123.example.com/", "http://012.0.0.1/"])
def test_ordinary_hosts_still_open(url):
    assert check_url(url) == url


# ===== fuzzy: common typos work again, sensitive apps never do ============================================================
TYPO_APPS = {"notes": "Notes", "calendar": "Calendar", "spotify": "Spotify", "preview": "Preview", "finder": "Finder",
             "terminal": "Terminal", "alacritty": "Alacritty", "docker": "Docker", "screen sharing": "Screen Sharing",
             "passwords": "Passwords", "system settings": "System Settings", "xcode": "Xcode", "warp": "Warp"}


@pytest.mark.parametrize("said,tool,arg", [
    ("open calender", "open_url", "https://calendar.google.com/"), ("open crome", "open_app", "Google Chrome"),
    ("open spotifi", "open_app", "Spotify"), ("open preveiw", "open_app", "Preview"), ("open note", "open_app", "Notes"),
    ("open finer", "open_app", "Finder"), ("open finders", "open_app", "Finder")])  # fmt: skip
def test_common_typos_and_singulars_work_again(said, tool, arg):
    assert routed(said, TYPO_APPS) == [(tool, arg)]


@pytest.mark.parametrize("said", ["open alacrity", "open alacrit", "open dockr", "open scren sharing", "open xcod", "open warpp",
                                  "open terminl", "open password", "open pasword", "open sistem settings"])
def test_near_misses_of_sensitive_and_remote_control_apps_never_open(said):
    assert routed(said, TYPO_APPS) is None


@pytest.mark.parametrize("said,app", [("open alacritty", "Alacritty"), ("open docker", "Docker"), ("open xcode", "Xcode"),
                                      ("open terminals", "Terminal"), ("open passwords", "Passwords")])
def test_exact_names_still_open_sensitive_apps(said, app):
    assert routed(said, TYPO_APPS) == [("open_app", app)]


# ===== truthful replies =============================================================================================================
@pytest.mark.parametrize("utterance", ["message bob that I am late", "text bob I am late", "tell bob I am late", "notify the team"])
def test_message_text_tell_notify_as_verbs_are_send_requests(utterance):
    assert truthful_reply("Sent!", drafted=False, utterance=utterance) == NOTHING_SENT_REPLY


@pytest.mark.parametrize("reply", ["It has not yet been sent.", "It has not actually been sent.", "That wasn't sent."])
def test_more_negated_forms_are_not_claims(reply):
    assert truthful_reply(reply, drafted=True, utterance="send it") == reply


@pytest.mark.parametrize("utterance", ["what happened with the message", "did the text arrive", "who will tell me"])
def test_nouns_and_questions_are_not_send_requests(utterance):
    assert truthful_reply("It was sent yesterday.", drafted=False, utterance=utterance) == "It was sent yesterday."


# ===== smaller =========================================================================================================================
def test_the_stop_note_is_first_and_on_one_line_so_nothing_can_cut_it_off():
    r = Runner("not found\n")
    res = Agent(None, Toolbox(r, frontmost=lambda: "com.google.Chrome")).handle("switch to the jira tab and close this tab")
    assert "\n" not in res.text and res.text.startswith("Stopped at step 1 of 2 (1 not run)")


def test_a_stop_note_survives_very_long_results():
    class LongTitles(Runner):
        n = 0

        def __call__(self, argv):
            import subprocess

            self.calls.append(argv)
            if "--" in argv:  # switch_tab: the first two succeed with 110-char titles, the third fails
                LongTitles.n += 1
                out = "ok:" + "T" * 110 if LongTitles.n < 3 else "not found"
                return subprocess.CompletedProcess(argv, 0, out + "\n", "")
            return subprocess.CompletedProcess(argv, 0, "ok", "")

    res = Agent(None, Toolbox(LongTitles(), frontmost=lambda: "com.google.Chrome")).handle(
        "switch to the a tab and switch to the b tab and switch to the c tab and close this tab")
    assert len(res.text) <= 300 and res.text.startswith("Stopped at step 3 of 4 (1 not run)")
    assert res.untrusted and res.spoken  # titles are never read aloud, but the failure is


def test_dropped_actions_are_mentioned_on_the_model_reply_path_too(cfg, fake_llm, runner):
    calls = [{"id": f"c{i}", "type": "function", "function": {"name": "list_tabs", "arguments": "{}"}} for i in range(12)]
    fake_llm.replies = [{"role": "assistant", "content": None, "tool_calls": calls}, {"role": "assistant", "content": "Two tabs."}]
    runner.stdout = "a\n"
    res = Agent(LLMClient(cfg), Toolbox(runner)).handle("show me everything possible right now")
    assert res.text.startswith(f"(only the first {MAX_CALLS_PER_STEP} actions per step were run)") and "Two tabs." in res.text


def test_an_empty_wake_word_adds_no_empty_vocabulary_entry():
    assert "" not in command_vocabulary("")
    assert "Type" in command_vocabulary("")


def test_no_inherited_provider_digest_check():
    from jarvis import cli

    assert not hasattr(cli, "_digest_note")


@pytest.mark.parametrize("url", [
    "http://169.254.169.254\\", "http://169.254.169.254\\.good.com/", "http://169.254.169.254\\/x", "http://good.com\\@169.254.169.254/",
    "http://169%C2%AD.254.169.254/", "http://169.254.169​.254/", "http://169.254.169.⁠254/", "http://169.254.0x/",
    "http://100.100.100.200/", "http://192.0.0.192/", "http://[64:ff9b::a9fe:a9fe]/", "http://münchen.de/", "http://[fe80::1%25en0]/"])  # fmt: skip
def test_cycle3_url_bypasses_are_closed(url):
    with pytest.raises(ValueError):
        check_url(url)


# ===== speech: the failure is heard even when the text has tab titles ==============================================================
def test_a_failed_step_is_spoken_with_a_fixed_line_even_though_tab_titles_are_never_spoken(tmp_path):
    spoken = []

    class STT:
        def transcribe_samples(self, _):
            return "Computer, switch to the secret project tab and close this tab."

    fb = Feedback(enabled=True, speak=True, popen=lambda argv, **k: spoken.append(argv) if argv[0] == "say" else None)
    fb.muted = lambda: False
    r = Runner("ok:SECRET PROJECT TITLE\n")  # first step succeeds (an untrusted title), second fails
    tb = Toolbox(r, frontmost=lambda: "com.apple.TextEdit")  # Chrome is not in front: "close tab" refuses there
    ctl = HandsFree(STT(), Agent(None, tb), DryTyper(out=lambda s: None), fb, ActivityLog(tmp_path / "l.jsonl"),
                    frontmost=lambda: "com.apple.TextEdit")  # fmt: skip
    ctl.on_utterance(np.zeros(4, dtype="float32"))
    said = " ".join(a[2] for a in spoken)
    # the last step failed, so nothing was skipped, but it is heard: a fixed line ("close tab" in TextEdit has its own)
    assert ("A step failed." in said or "I don't know tabs in this app." in said) and "SECRET" not in said


# ===== fuzzy: allow-list, not a longer deny-list ====================================================================================
SYNTHETIC_APPS = {"cursor": "Cursor", "ollama": "Ollama", "postman": "Postman", "dbeaver": "DBeaver", "time machine": "Time Machine",
                "migration assistant": "Migration Assistant", "iphone mirroring": "iPhone Mirroring", "1password": "1Password", "safari": "Safari",
                "spotify": "Spotify", "telegram": "Telegram", "notes": "Notes", "slack": "Slack", "preview": "Preview"}


@pytest.mark.parametrize("said", ["open cursr", "open curso", "open cursory", "open olama", "open postmn", "open dbeavr", "open time machin",
                                  "open migration assistnt", "open 1pasword", "open iphone mirorring"])
def test_a_near_miss_never_launches_an_app_outside_the_safe_list(said):
    assert routed(said, SYNTHETIC_APPS) is None


@pytest.mark.parametrize("said,app", [("open cursor", "Cursor"), ("open ollama", "Ollama"), ("open 1password", "1Password"),
                                      ("open postman", "Postman")])
def test_exact_names_of_any_installed_app_still_open(said, app):
    assert routed(said, SYNTHETIC_APPS) == [("open_app", app)]


@pytest.mark.parametrize("said,app", [("open safri", "Safari"), ("open spotifi", "Spotify"), ("open telegam", "Telegram"), ("open preveiw", "Preview")])
def test_typos_of_common_consumer_apps_still_work(said, app):
    assert routed(said, SYNTHETIC_APPS) == [("open_app", app)]


# ===== wake: split forms need a command we understand =================================================================================
@pytest.mark.parametrize("text", ["Compute her what time is it", "compute her new salary", "Compute her open rate", "compute er how much"])
def test_split_mishearings_do_not_wake_on_ordinary_talk(text):
    assert split_wake(text, "computer")[0] is False


@pytest.mark.parametrize("text", ["Compute her open gmail", "compute er volume down", "Compute her, what time is it"])
def test_split_mishearings_wake_when_a_command_follows_or_there_is_a_pause(text):
    assert split_wake(text, "computer")[0] is True


@pytest.mark.parametrize("utterance", ["can you message bob", "hey message bob", "okay, message bob", "could you text bob", "will you notify the team"])
def test_mid_sentence_message_requests_are_send_requests(utterance):
    assert truthful_reply("Sent.", drafted=False, utterance=utterance) == NOTHING_SENT_REPLY


# ===== cycle 4: host allow-list, IPv6 embeddings, split-wake dictation, redact never raises, shared line budget ======
@pytest.mark.parametrize("url", [
    "http://169.254.169.254\x1f/", "http://169.254.169.254\x0b/", "http://169.254.169.254\x00/", "http://169.254.169.254 /",
    "http://169.254.169.254\xa0/", "http://[fd00:ec2::254%25eth0]/", "http://[::ffff:0:a9fe:a9fe]/", "http://[::a9fe:a9fe]/",
    "http://[2002:a9fe:a9fe::1]/", "http://[64:ff9b:1::a9fe:a9fe]/", "https://bücher.example/",
])
def test_hosts_outside_the_expected_characters_or_hiding_metadata_addresses_are_refused(url):
    with pytest.raises(ValueError):
        check_url(url)


@pytest.mark.parametrize("url", [
    "https://xn--bcher-kva.example/", "https://EXAMPLE.com/", "https://my_host.example/", "https://123.example.com/",
    "http://localhost:3000/", "http://[::1]:8080/", "https://[2001:db8::1]/", "https://example.com./",
])
def test_more_ordinary_hosts_still_open(url):
    assert check_url(url)


@pytest.mark.parametrize("text", ["compute her type", "compute her start typing", "compute her dictate"])
def test_split_wake_with_a_dictation_request_wakes(text):
    assert split_wake(text, "computer")[0] is True


def test_redact_never_raises(monkeypatch):
    def boom(_):
        raise RuntimeError("router bug")

    monkeypatch.setattr("jarvis.handsfree.route_all", boom)
    assert redact("open gmail") == "[model command]"


def test_the_last_failing_line_survives_the_shared_width_budget():
    from jarvis.agent import MAX_REPLY_CHARS, speakable
    from jarvis.tools import ToolResult

    results = [ToolResult(True, f"step {i} " + "x" * 200) for i in range(5)] + [ToolResult(False, "FAILED: no such app")]
    out = speakable(results)
    assert len(out) <= MAX_REPLY_CHARS + 20 and out.endswith("FAILED: no such app")


def test_a_backslash_anywhere_in_a_url_is_refused():
    with pytest.raises(ValueError):
        check_url("https://good.example/a\\b")  # Chrome reads "\" as "/"


@pytest.mark.parametrize("url", ["https://exa%6Dple.com/", "https://exa­mple.com/", "https://exa​mple.com/"])
def test_hosts_are_checked_the_way_a_browser_spells_them(url):
    assert check_url(url) == url  # %-escapes decode and invisible characters are skipped, so these are example.com
