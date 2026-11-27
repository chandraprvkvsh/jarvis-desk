from pathlib import Path

import pytest

from jarvis.linux import launch
from jarvis.tools import Toolbox, check_url

ENTRY = """[Desktop Entry]
Type=Application
Name=XTerm
Name[de]=Terminal X
Exec=xterm
"""


def test_parse_entry():
    assert launch.parse_entry(ENTRY)["Name"] == "XTerm"
    assert launch.parse_entry(ENTRY + "NoDisplay=true\n") is None
    assert launch.parse_entry("[Desktop Entry]\nType=Link\nName=x\nExec=y\n") is None
    assert launch.parse_entry("[Other]\nName=x\nExec=y\n") is None


def test_scan_and_resolve(tmp_path):
    (tmp_path / "xterm.desktop").write_text(ENTRY)
    (tmp_path / "evil.desktop").write_text("[Desktop Entry]\nType=Application\nName=-rf --no-preserve-root\nExec=x\n")
    (tmp_path / "hidden.desktop").write_text("[Desktop Entry]\nType=Application\nName=Hid\nExec=x\nHidden=true\n")
    found = launch.scan([tmp_path])
    assert set(found) == {"xterm"}  # the dash-leading name and the hidden entry are skipped
    ln = launch.LinuxLauncher(lambda: found, which=lambda n: "/usr/bin/" + n)
    assert ln.app_argv("XTerm") == ["gio", "launch", str(tmp_path / "xterm.desktop")]
    assert ln.app_argv("nothing") is None
    assert ln.app_argv("-rf") is None and ln.app_argv("xterm; reboot") is None and ln.app_argv("a\nb") is None


def test_app_argv_falls_back_to_gtk_launch():
    ln = launch.LinuxLauncher(lambda: {"x": ("X", Path("/usr/share/applications/org.x.App.desktop"))},
                              which=lambda n: "/b/" + n if n == "gtk-launch" else None)
    assert ln.app_argv("x") == ["gtk-launch", "org.x.App"]
    ln2 = launch.LinuxLauncher(lambda: {"x": ("X", Path("/a/b.desktop"))}, which=lambda n: None)
    assert ln2.app_argv("x") is None


@pytest.mark.parametrize("url", [
    "https://example.com/a b?q='x'\"y\"&z=`id`$(id)",
    "https://example.com/line\nbreak",
    "https://example.com/-rf",
    "http://example.com/;reboot",
])
def test_url_argv_encodes_everything_unsafe(url):
    argv = launch.url_argv(url)
    assert argv[0] == "xdg-open" and len(argv) == 2 and argv[1].startswith("http")
    assert not any(c in argv[1] for c in " '\"`\n\r\t<>\\{}|^")
    assert "$(" not in argv[1] and "`" not in argv[1]


def test_url_argv_refuses_other_schemes():
    for u in ("-h", "file:///etc/passwd", "javascript:alert(1)", "--version", "ftp://x"):
        with pytest.raises(ValueError):
            launch.url_argv(u)


def test_folder_argv_is_absolute():
    assert launch.folder_argv(Path("/srv/data/Downloads")) == ["xdg-open", "/srv/data/Downloads"]
    with pytest.raises(ValueError):
        launch.folder_argv(Path("-rf"))


# --- through the Toolbox on Linux ---
def box(runner, **kw):
    return Toolbox(runner=runner, **kw)


def test_open_url_on_linux_uses_xdg_open_only(runner):
    r = box(runner).open_url("https://example.com/a b")
    assert r.ok and runner.calls == [["xdg-open", "https://example.com/a%20b"]]


def test_open_url_validation_still_applies(runner):
    for bad in ("file:///etc/passwd", "https://good.com\\@evil.com", "https://user:pw@example.com/", "-h"):
        assert not box(runner).open_url(bad).ok
    assert runner.calls == []


def test_open_app_on_linux(runner, monkeypatch, tmp_path):
    (tmp_path / "xterm.desktop").write_text(ENTRY)
    monkeypatch.setattr(launch, "scan", lambda dirs=None: {"xterm": ("XTerm", tmp_path / "xterm.desktop")})
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/" + n)
    r = box(runner).open_app("XTerm")
    assert r.ok and runner.calls == [["gio", "launch", str(tmp_path / "xterm.desktop")]]
    assert not box(runner).open_app("-rf").ok and not box(runner).open_app("Nope").ok
    assert len(runner.calls) == 1


def test_open_folder_missing_dir(runner, monkeypatch, tmp_path):
    monkeypatch.setattr("jarvis.tools.FOLDERS", {"downloads": tmp_path / "nope", "home": tmp_path})
    assert not box(runner).open_folder("downloads").ok
    assert box(runner).open_folder("home").ok and runner.calls == [["xdg-open", str(tmp_path)]]


def test_draft_email_goes_to_xdg_open_encoded(runner):
    r = box(runner).draft_email(to="a@b.co", subject="Hi `id`", body="line1\nline2 \"q\"")
    argv = runner.calls[0]
    assert r.ok and argv[0] == "xdg-open" and "\n" not in argv[1] and "`" not in argv[1]


def test_check_url_is_the_gate():
    assert check_url("https://example.com/")
