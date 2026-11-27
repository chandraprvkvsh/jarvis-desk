"""Portable colour parsing regressions, independent of AppKit image generation."""

from jarvis.screen.som import COLOR_NAMES, color_words, name_rgb, strip_colors


def test_yellow_is_a_colour_and_help_is_an_action_label():
    assert "yellow" in COLOR_NAMES and "help" not in COLOR_NAMES
    assert name_rgb(1.0, 1.0, 0.0) == "yellow"
    assert color_words("click the yellow Help button") == ["yellow"]
    assert strip_colors("yellow Help button") == "Help button"
    assert strip_colors("Help") == "Help"
