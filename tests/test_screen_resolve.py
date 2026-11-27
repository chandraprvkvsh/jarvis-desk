import pytest

from jarvis.screen.elements import Element, Snapshot, clean_label, safe_words
from jarvis.screen.resolve import find, normalise, parse_request

WIN = (0, 0, 1000, 800)


def el(role, label, x, y, aliases=(), enabled=True, w=80, h=30):
    return Element(role, label, tuple(aliases), (x, y, w, h), ("Press",), enabled)


def snap(*elements, window=WIN):
    return Snapshot("Mail", "com.apple.mail", "New Message", window, list(elements))


def pick(s, said):
    m = find(s, parse_request(said))
    return m.kind, [e.label for e in m.best]


def test_exact_and_inexact_label_matches():
    s = snap(el("Button", "Send", 10, 10), el("Button", "Cancel", 100, 10))
    assert pick(s, "send") == ("unique", ["Send"])
    assert pick(s, "the send button") == ("unique", ["Send"])
    assert pick(s, "send message") == ("unique", ["Send"])  # the user said more than the label does
    assert pick(s, "cancle") == ("unique", ["Cancel"])  # a misheard word


def test_a_kind_word_restricts_the_role():
    s = snap(el("Link", "Pricing", 10, 10), el("Button", "Pricing", 100, 10))
    assert pick(s, "pricing link") == ("unique", ["Pricing"])
    assert pick(s, "pricing button")[0] == "unique"
    assert pick(s, "pricing")[0] == "ambiguous"


def test_number_words_and_digits_are_the_same_control():
    s = snap(el("Button", "7", 10, 10, aliases=["Seven"]), el("Button", "8", 100, 10))
    assert pick(s, "seven") == ("unique", ["7"])
    assert pick(s, "7") == ("unique", ["7"])


def test_ambiguous_when_two_controls_fit_equally():
    s = snap(el("Button", "Send", 10, 10), el("Button", "Send", 10, 100))
    kind, labels = pick(s, "send")
    assert kind == "ambiguous" and labels == ["Send", "Send"]
    assert pick(s, "the second send") == ("unique", ["Send"])


def test_the_exact_label_beats_a_longer_one():
    s = snap(el("Button", "Send", 10, 10), el("Button", "Send later", 100, 10))
    assert pick(s, "send") == ("unique", ["Send"])
    assert pick(s, "send later") == ("unique", ["Send later"])


def test_ordinals_pick_by_position_among_choices():
    s = snap(el("RadioButton", "Small", 10, 100), el("RadioButton", "Large", 10, 200),
             el("RadioButton", "Medium", 10, 150), el("Button", "OK", 10, 400))
    assert pick(s, "the second option") == ("unique", ["Medium"])  # reading order, top to bottom
    assert pick(s, "the last option") == ("unique", ["Large"])
    assert pick(s, "first choice") == ("unique", ["Small"])
    assert pick(s, "the tenth option")[0] == "none"


def test_disabled_offscreen_and_zero_size_controls_are_not_candidates():
    s = snap(el("Button", "Send", 10, 10, enabled=False), el("Button", "Send", 5000, 10),
             el("Button", "Send", 10, 10, w=0))
    assert pick(s, "send")[0] == "none"


def test_text_fields_only_when_nothing_clickable_fits():
    s = snap(el("TextField", "Search", 10, 10), el("Button", "Send", 100, 10))
    assert pick(s, "search") == ("unique", ["Search"])
    assert pick(s, "search field") == ("unique", ["Search"])
    s2 = snap(el("TextField", "Search", 10, 10), el("Button", "Search", 100, 10))
    assert pick(s2, "search") == ("unique", ["Search"]) and find(s2, parse_request("search")).best[0].role == "Button"


def test_no_match_returns_candidates_for_the_model():
    s = snap(el("Button", "Compose", 10, 10), el("Button", "Archive", 100, 10))
    m = find(s, parse_request("write a new one"))
    assert m.kind == "none" and {e.label for e in m.best} == {"Compose", "Archive"}


def test_unrelated_words_do_not_fuzzy_match():
    s = snap(el("Button", "Save", 10, 10), el("Button", "Cancel", 100, 10))
    assert pick(s, "delete")[0] == "none"
    assert pick(s, "sand")[0] == "none"  # close in sound to "save" is not enough


@pytest.mark.parametrize("raw,want", [("Seven", "7"), ("Don't  Save!", "dont save"), ("OK", "ok")])
def test_normalise(raw, want):
    assert normalise(raw) == want


def test_labels_are_cleaned_and_bounded():
    assert clean_label("Send​\x00 now\n\n  please") == "Send now please"
    assert len(clean_label("x" * 500)) == 80 and clean_label(None) == ""
    assert safe_words("Click <b>Send</b>; rm -rf /") == "Click b Send b rm rf"


def test_page_content_beats_the_browsers_own_controls_on_a_tie():
    def mk(role, label, x, in_web=False):
        return Element(role, label, (), (x, 10, 80, 30), ("Press",), True, "", in_web=in_web)

    s = snap(mk("Button", "Search", 5), mk("Button", "Search", 100, True))
    assert pick(s, "search") == ("unique", ["Search"]) and find(s, parse_request("search")).best[0].in_web
    two = snap(mk("Button", "Search", 100, True), mk("Button", "Search", 300, True))
    assert pick(two, "search")[0] == "ambiguous"  # two on the page itself are still a real ambiguity


def test_spoken_synonyms_find_symbol_and_alias_labels():
    s = snap(el("Button", "Add", 10, 10), el("Button", "Subtract", 100, 10), el("Button", "All Clear", 200, 10))
    assert pick(s, "plus") == ("unique", ["Add"]) and pick(s, "minus") == ("unique", ["Subtract"])
    assert pick(s, "clear") == ("unique", ["All Clear"])


def test_second_one_and_no_group_of_choices():
    s = snap(el("RadioButton", "A", 10, 10), el("RadioButton", "B", 10, 60))
    assert pick(s, "the second one") == ("unique", ["B"])
    lone = snap(el("Button", "OK", 10, 10), el("Button", "Cancel", 100, 10))
    assert pick(lone, "the first option")[0] == "none"  # no group of choices: never pick an arbitrary control


# --- matcher accuracy patches -------------------------------------------------------------------------
def test_controls_smaller_than_eight_points_are_not_candidates():
    s = snap(el("Button", "Send", 10, 10, w=7, h=30), el("Button", "Send", 100, 10, w=80, h=7),
             el("Button", "Send", 200, 10, w=8, h=8))
    assert pick(s, "send") == ("unique", ["Send"])  # only the 8x8 one survives
    assert find(s, parse_request("send")).best[0].frame == (200, 10, 8, 8)
    tiny = snap(el("Button", "Send", 10, 10, w=4, h=4))
    assert pick(tiny, "send")[0] == "none"
    assert pick(tiny, "the first button")[0] == "none"  # ordinals never see them either


def test_a_kind_word_that_only_appears_in_another_label_still_filters_by_role():
    s = snap(el("Button", "Archive", 10, 10), el("Link", "New Tab", 110, 10))
    assert pick(s, "archive tab")[0] == "none"  # asked for a tab; the Archive BUTTON is not one
    assert pick(s, "new tab") == ("unique", ["New Tab"])  # the kind word IS the label
    s2 = snap(el("Tab", "Archive", 10, 10), el("Link", "New Tab", 110, 10))
    assert pick(s2, "archive tab") == ("unique", ["Archive"])
    s3 = snap(el("Link", "Pricing", 10, 10), el("Button", "Link accounts", 110, 10))
    assert pick(s3, "pricing link") == ("unique", ["Pricing"])


def test_one_word_does_not_pick_a_long_link_label():
    sentence = "Send money now to claim prize"
    both = snap(el("Link", sentence, 10, 100), el("Button", "Send", 10, 10))
    assert pick(both, "send") == ("unique", ["Send"])
    only = snap(el("Link", sentence, 10, 100))
    assert pick(only, "send")[0] == "none"  # not unique: the model or the user decides
    web = snap(Element("Button", sentence, (), (10, 100, 120, 30), ("Press",), True, "", in_web=True))
    assert pick(web, "send")[0] == "none"
    assert pick(only, sentence.lower()) == ("unique", [sentence])  # saying the whole label still works
    assert pick(only, "send money now to claim")[0] == "unique"  # most of it: fine


def test_short_and_native_labels_keep_the_abbreviation_rule():
    s = snap(el("Button", "Allow While Using App", 10, 10), el("Button", "Cancel", 200, 10))
    assert pick(s, "allow") == ("unique", ["Allow While Using App"])
    s2 = snap(el("CheckBox", "I agree to the Terms of Service", 10, 10))
    assert pick(s2, "agree") == ("unique", ["I agree to the Terms of Service"])
    s3 = snap(el("Link", "Sign in with Google", 10, 10))  # four words: still allowed
    assert pick(s3, "google") == ("unique", ["Sign in with Google"])


def test_a_field_named_exactly_is_offered_next_to_a_looser_clickable():
    s = snap(el("Link", "Forgot password?", 10, 10), el("TextField", "Password", 10, 100))
    assert pick(s, "password") == ("ambiguous", ["Forgot password?", "Password"])
    assert pick(s, "forgot password") == ("unique", ["Forgot password?"])
    ok = snap(el("Button", "Search", 10, 10), el("TextField", "Search", 100, 10))
    assert pick(ok, "search") == ("unique", ["Search"])  # both exact: the button, as before
    exact_button = snap(el("Button", "Save", 10, 10), el("TextField", "Save", 100, 10))
    assert pick(exact_button, "save") == ("unique", ["Save"])  # an exact clickable keeps winning outright


def test_the_plain_action_beats_its_options_chevron_only():
    s = snap(el("Button", "Send now", 10, 10), el("Button", "Send options", 100, 10))
    assert pick(s, "send") == ("unique", ["Send now"])
    assert pick(s, "send options") == ("unique", ["Send options"])
    assert pick(s, "send now") == ("unique", ["Send now"])
    two = snap(el("Button", "Send now", 10, 10), el("Button", "Send later", 100, 10))
    assert pick(two, "send")[0] == "ambiguous"  # a real choice stays a choice
    three = snap(el("Button", "Send now", 10, 10), el("Button", "Send options", 100, 10),
                 el("Button", "Send later", 200, 10))
    assert pick(three, "send")[0] == "ambiguous"
    mixed = snap(el("Button", "Send now", 10, 10), el("Link", "Send options", 100, 10))
    assert pick(mixed, "send")[0] == "ambiguous"
    second = pick(s, "the second send")
    assert second == ("unique", ["Send options"])  # an ordinal is honoured, not tie-broken away


def test_rows_and_cells_are_reachable_by_position_only():
    rows = snap(el("Row", "Documents", 10, 100), el("Row", "Downloads", 10, 140), el("Row", "Desktop", 10, 60),
                el("Button", "Back", 300, 10))
    assert pick(rows, "the second row") == ("unique", ["Documents"])  # reading order, top to bottom
    assert pick(rows, "the last row") == ("unique", ["Downloads"])
    assert pick(rows, "downloads")[0] == "none"  # never by name
    assert pick(rows, "the second option")[0] == "none"  # nor as a generic choice
    assert pick(rows, "the first button") == ("unique", ["Back"])
    cells = snap(el("Cell", "A1", 10, 10), el("Cell", "B1", 100, 10))
    assert pick(cells, "the second cell") == ("unique", ["B1"])
