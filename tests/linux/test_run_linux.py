from jarvis.linux._run import child_env, wid_hex


def test_xdotool_gets_a_utf8_locale_when_the_current_one_is_not():
    assert child_env(["xdotool", "type"], {"LANG": "C"})["LC_ALL"] == "C.UTF-8"
    assert child_env(["xdotool", "type"], {})["LC_ALL"] == "C.UTF-8"
    assert child_env(["xdotool", "type"], {"LANG": "en_US.UTF-8"}) is None
    assert child_env(["wmctrl", "-l"], {"LANG": "C"}) is None


def test_wid_hex_is_built_from_an_int():
    assert wid_hex(0x4200003) == "0x04200003"
