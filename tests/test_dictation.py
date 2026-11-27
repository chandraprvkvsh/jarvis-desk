import pytest

from jarvis.dictation import Action, DictationSession, perform, start_request


class FakeTyper:
    """Applies actions to a text buffer, like a real editor would."""

    def __init__(self):
        self.buf = ""

    def type_text(self, text):
        self.buf += text

    def press(self, key):
        assert key == "return"
        self.buf += "\n"

    def backspace(self, count):
        assert count <= len(self.buf), "tried to delete more than was typed"
        self.buf = self.buf[: len(self.buf) - count]


def dictate(*utterances):
    s, t = DictationSession(), FakeTyper()
    s.begin()
    for u in utterances:
        perform(s.feed(u), t)
    return s, t.buf


@pytest.mark.parametrize(
    "said,starts,text",
    [
        ("type", True, ""),
        ("Type.", True, ""),
        ("start typing", True, ""),
        ("Start dictation.", True, ""),
        ("dictate", True, ""),
        ("please type", True, ""),
        ("type hello there", True, "hello there"),
        ("Type thanks for the update.", True, "thanks for the update."),
        ("typewriter repair near me", False, ""),
        ("what is a type", False, ""),
        ("open gmail", False, ""),
        ("stop typing", False, ""),
    ],
)
def test_start_request(said, starts, text):
    assert start_request(said) == (starts, text)


def test_utterances_join_with_single_spaces():
    _, buf = dictate("Hello world.", "This is a test.")
    assert buf == "Hello world. This is a test."


def test_new_line_and_paragraph():
    _, buf = dictate("First line. New line. Second line. New paragraph. Third.")
    assert buf == "First line.\nSecond line.\n\nThird."


def test_no_leading_space_after_a_newline():
    _, buf = dictate("One.", "New line.", "Two.")
    assert buf == "One.\nTwo."


def test_scratch_that_removes_the_last_utterance_exactly():
    _, buf = dictate("Keep this.", "Remove this part.", "Scratch that.")
    assert buf == "Keep this."


def test_scratch_that_twice_and_on_empty_is_safe():
    _, buf = dictate("A.", "B.", "Scratch that.", "Scratch that.", "Scratch that.")
    assert buf == ""


def test_scratch_that_undoes_a_newline():
    _, buf = dictate("Line one.", "New line.", "Scratch that.", "More.")
    assert buf == "Line one. More."


def test_scratch_inside_one_utterance_when_set_off_by_a_pause():
    _, buf = dictate("Wrong words, scratch that, Right words.")
    assert buf == "Right words."


def test_run_together_scratch_phrase_stays_literal():
    _, buf = dictate("Wrong words scratch that Right words.")
    assert buf == "Wrong words scratch that Right words."


def test_stop_typing_ends_the_session_and_types_the_text_before_it():
    s, buf = dictate("See you tomorrow. Stop typing.")
    assert buf == "See you tomorrow." and not s.active


def test_stop_alone_types_nothing():
    s, buf = dictate("Stop typing.")
    assert buf == "" and not s.active


@pytest.mark.parametrize("phrase", ["stop dictation", "End dictation.", "stop dictating"])
def test_stop_variants(phrase):
    s, _ = dictate(f"Done. {phrase}")
    assert not s.active


def test_text_after_stop_is_not_typed():
    s = DictationSession()
    s.begin()
    actions = s.feed("Bye. Stop typing. This must not appear.")
    assert actions[-1] == Action("stop") and all(a.kind != "type" or "must not" not in a.text for a in actions)


def test_command_words_inside_other_words_are_literal():
    _, buf = dictate("The newline character and a stopwatch.")
    assert buf == "The newline character and a stopwatch."


def test_period_and_comma_are_typed_as_words():
    _, buf = dictate("The word period ends a sentence.")
    assert "period" in buf


def test_empty_and_punctuation_only_utterances_type_nothing():
    assert dictate("", "   ", ".", "...")[1] == ""


def test_begin_resets_history():
    s = DictationSession()
    s.begin()
    s.feed("Old text.")
    s.begin()
    assert s.feed("Scratch that.") == []  # nothing from the earlier session can be undone


# --- stray commas before commands, lowercase after a line break ---------
def test_stray_comma_before_a_command_phrase_is_dropped():
    _, buf = dictate("This is my first line, new line, this is the second line.")
    assert buf == "This is my first line\nThis is the second line."


def test_text_after_a_line_break_is_capitalised():
    _, buf = dictate("One. New line. two. New paragraph. three.")
    assert buf == "One.\nTwo.\n\nThree."


def test_text_after_scratch_that_is_capitalised_at_a_line_start():
    _, buf = dictate("First. New line. wrong, scratch that, a better line, stop typing.")
    assert buf == "First.\nA better line"


def test_midline_text_is_not_capitalised():
    _, buf = dictate("Hello there.", "and more text.")
    assert buf == "Hello there. and more text."


def test_capitalising_skips_leading_digits_and_symbols():
    _, buf = dictate("Intro. New line. 3 items. New line. (see above)")
    assert buf == "Intro.\n3 items.\n(See above)"


def test_a_comma_at_the_end_of_a_normal_utterance_is_kept():
    _, buf = dictate("Dear Sam,", "thanks for the note.")
    assert buf == "Dear Sam, thanks for the note."
