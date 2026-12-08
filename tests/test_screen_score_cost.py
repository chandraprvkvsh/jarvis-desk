"""Reject ineligible fuzzy candidates before doing expensive sequence matching."""
from unittest.mock import patch

import pytest

from jarvis.screen.elements import Element
from jarvis.screen.resolve import _score


@pytest.mark.parametrize("target,label", [("open", "Zebra"), ("click", "Go"), ("cancel", "Save")])
def test_ineligible_fuzzy_candidate_never_runs_sequence_matcher(target, label):
    with patch("jarvis.screen.resolve.SequenceMatcher", side_effect=AssertionError("unnecessary fuzzy work")):
        assert _score(target, Element("Button", label)) == 0


def test_eligible_typo_still_matches_and_primary_exact_name_still_wins():
    assert _score("cancle", Element("Button", "Cancel")) >= 0.8
    assert _score("cancel", Element("Button", "Cancel", aliases=("cancle",))) == 1
