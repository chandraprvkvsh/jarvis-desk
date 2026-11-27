# ruff: noqa: E501
"""Regenerate tests/data/router_golden.json from tests/data/router_phrases.txt (then READ the diff before committing)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from jarvis import router  # noqa: E402

DATA = Path(__file__).resolve().parent / "data"
FAKE_APPS = {  # a fixed fake machine so the answers do not depend on what is installed
    "notes": "Notes", "calendar": "Calendar", "spotify": "Spotify", "telegram": "Telegram", "preview": "Preview", "finder": "Finder",
    "terminal": "Terminal", "alacritty": "Alacritty", "docker": "Docker", "screen sharing": "Screen Sharing", "passwords": "Passwords",
    "system settings": "System Settings", "script editor": "Script Editor", "automator": "Automator", "shortcuts": "Shortcuts",
    "activity monitor": "Activity Monitor", "disk utility": "Disk Utility", "contacts": "Contacts", "weather": "Weather",
    "clock": "Clock", "warp": "Warp", "slack": "Slack", "safari": "Safari", "mail": "Mail", "messages": "Messages",
}  # fmt: skip


def phrases():
    return [ln.strip("\n") for ln in (DATA / "router_phrases.txt").read_text().splitlines() if ln.strip() and not ln.startswith("#")]


def answer(phrase):
    router.installed_apps = lambda *a, **k: FAKE_APPS
    r = router.route_all(phrase)
    return None if r is None else [[x.tool, x.args] for x in r]


if __name__ == "__main__":
    golden = {p: answer(p) for p in phrases()}
    (DATA / "router_golden.json").write_text(json.dumps(golden, indent=1, ensure_ascii=False, sort_keys=True) + "\n")
    print(f"{len(golden)} phrases recorded")
