"""Router: speech-to-text sometimes glues the verb to the name ("OpenGmail"). The router
already understood that; the wake-word check did not, so "computer OpenGmail" was ignored as ordinary talk."""

import pytest

from jarvis.handsfree import split_wake
from jarvis.router import route

SITES = {"gmail": "https://mail.google.com", "google docs": "https://docs.google.com", "github": "https://github.com"}
APPS = {"notion": "Notion"}


@pytest.mark.parametrize("said,tool", [
    ("OpenGmail", "open_url"), ("opengmail.", "open_url"), ("Launchchrome", "open_app"), ("startfinder", "open_app"),
    ("opengoogledocs", "open_url"), ("OpenNotion", "open_app"), ("opendownloads", "open_folder"),
])  # fmt: skip
def test_the_router_splits_a_glued_verb_from_a_known_name(said, tool):
    r = route(said, SITES, APPS)
    assert r is not None and r.tool == tool


@pytest.mark.parametrize("said", [
    "computer OpenGmail", "Computer opengmail", "hey computer, OpenGmail", "computer openfinder",
    "computer launchchrome", "computer startfinder",
])  # fmt: skip
def test_a_glued_command_after_the_wake_word_is_a_command(said):
    ok, rest = split_wake(said, "computer")
    assert ok and rest.lower().replace(",", "").strip() in ("opengmail", "openfinder", "launchchrome", "startfinder")


@pytest.mark.parametrize("said", [
    "computer opener of the day", "computer openness matters", "computer startup ideas", "computer launchpad is slow",
    "computer open the door", "computer openness", "computer startup", "computer opener",
])  # fmt: skip
def test_ordinary_talk_that_starts_with_open_is_still_not_a_command(said):
    ok = split_wake(said, "computer")[0]
    assert ok is False or "door" in said  # "open the door" is a router command, as before
