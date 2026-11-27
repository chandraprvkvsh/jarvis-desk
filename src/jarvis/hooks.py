"""`jarvis hooks status|install|uninstall [--write]`: connect Claude Code and codex to agent alerts (alerts.py).

By default nothing is written: the command prints exactly what to merge into ~/.claude/settings.json (a Notification
hook for permission and idle prompts, and a Stop hook, both async with a 10 s timeout) and the `notify = [...]` line for
~/.codex/config.toml (a top-level key, so it must come before the first [table]). With --write it:
- refuses a symlink, a non-regular file, or a file (or folder) that is not yours; never creates ~/.claude or ~/.codex;
- backs the file up first (<file>.jarvis-bak-<UTC time>, mode 0600);
- adds only its own entries (other hooks stay exactly as they are; a codex `notify` that is not ours is never replaced:
  it refuses and prints the line so you can combine them by hand);
- writes a temp file next to it, checks it parses (and, for TOML, means exactly what it meant plus `notify`), keeps the
  file's mode, then replaces the file atomically and checks the result again.
`uninstall --write` removes only entries whose command is jarvis's own `notify-hook`.
The commands use the absolute path of this venv's `jarvis`, so it works when jarvis is not on PATH.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import stat
import sys
import time
import tomllib
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"
CODEX_CONFIG = Path.home() / ".codex" / "config.toml"
MATCHER = "permission_prompt|idle_prompt"
TIMEOUT_S = 10
MARK = "notify-hook"
CODEX_COMMENT = "# jarvis agent alerts (remove with: jarvis hooks uninstall --write)"
_SAFE_PATH = re.compile(r"/[^\x00-\x1f\x7f]{1,1000}")


class Refused(Exception):
    """Not written, and why (one line for the terminal)."""


def _uid() -> int:
    return os.getuid()


def default_exe() -> Path:
    """This venv's `jarvis` script, absolute (not resolved: a venv's python is a symlink to the base one)."""
    return Path(os.path.abspath(sys.executable)).parent / "jarvis"


def _check_exe(exe: Any) -> str:
    s = str(exe)
    if not _SAFE_PATH.fullmatch(s):
        raise Refused(f"the jarvis path {s!r} is not a plain absolute path")
    return s


def claude_command(exe: Any) -> str:
    return f"{shlex.quote(_check_exe(exe))} {MARK} claude"


def _handler(exe: Any) -> dict[str, Any]:
    return {"type": "command", "command": claude_command(exe), "async": True, "timeout": TIMEOUT_S}


def claude_snippet(exe: Any) -> dict[str, Any]:
    return {"hooks": {"Notification": [{"matcher": MATCHER, "hooks": [_handler(exe)]}],
                      "Stop": [{"hooks": [_handler(exe)]}]}}  # fmt: skip


def codex_argv(exe: Any) -> list[str]:
    return [_check_exe(exe), MARK, "codex"]


def codex_line(exe: Any) -> str:
    return "notify = " + json.dumps(codex_argv(exe))  # JSON strings are valid TOML basic strings


# --- Claude Code settings.json -----------------------------------------------------------------------------------
def _ours_argv(argv: Any, source: str) -> bool:
    """jarvis's own hook, from any venv: an absolute path to a program named exactly `jarvis`, then exactly
    `notify-hook <source>`. A program that merely has those words in its name or arguments is not ours."""
    return (isinstance(argv, list) and len(argv) == 3 and all(isinstance(a, str) for a in argv)
            and argv[0].startswith("/") and os.path.basename(argv[0]) == "jarvis" and argv[1:] == [MARK, source])


def _plain(cmd: str) -> bool:
    """No control or line-separator character anywhere: shlex reads a newline as a space, a shell as a new command."""
    return not any(unicodedata.category(c) in ("Cc", "Zl", "Zp") for c in cmd)


def _ours(h: Any) -> bool:
    if not (isinstance(h, dict) and isinstance(h.get("command"), str)) or not _plain(h["command"]):
        return False
    try:
        return _ours_argv(shlex.split(h["command"]), "claude")
    except ValueError:  # unbalanced quotes: not something we wrote
        return False


def _groups(data: Any) -> dict[str, list]:
    if not isinstance(data, dict):
        raise Refused("Claude Code settings are not a JSON object")
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise Refused("Claude Code settings: `hooks` is not an object")
    for event, groups in hooks.items():
        if not isinstance(groups, list) or not all(isinstance(g, dict) for g in groups):
            raise Refused(f"Claude Code settings: hooks.{event} is not a list of objects")
        for g in groups:
            if not isinstance(g.get("hooks", []), list):
                raise Refused(f"Claude Code settings: a hooks.{event} entry has no list of hooks")
    return hooks


def _this_exe(h: Any, exe: Any) -> bool:
    """Ours AND for this jarvis: compared as words (shlex), so a path quoted by hand ("..." or a backslash before a
    space) is the same command as the one we write."""
    try:
        return _ours(h) and shlex.split(h["command"]) == [_check_exe(exe), MARK, "claude"]
    except ValueError:
        return False


EVENTS = (("Notification", MATCHER), ("Stop", None))


def _has(hooks: dict[str, list], event: str, matcher: str | None, exe: Any) -> bool:
    return any(g.get("matcher") == matcher and any(_this_exe(h, exe) for h in g.get("hooks", []))
               for g in hooks.get(event, []))  # fmt: skip


def claude_status(data: Any, exe: Any) -> str:
    """installed | partial (only some events, for this path) | missing | stale (ours, for another jarvis path)."""
    try:
        hooks = _groups(data if data is not None else {})
    except Refused:
        return "missing"
    present = [_has(hooks, event, matcher, exe) for event, matcher in EVENTS]
    if all(present):
        return "installed"
    if any(_ours(h) and not _this_exe(h, exe) for groups in hooks.values() for g in groups for h in g.get("hooks", [])):
        return "stale"
    return "partial" if any(present) else "missing"


def claude_remove(data: Any) -> dict[str, Any]:
    """A copy without jarvis's handlers; groups and events left empty BY THAT are dropped, nothing else changes."""
    new = copy.deepcopy(data if data is not None else {})
    hooks = _groups(new)
    for event in list(hooks):
        kept = []
        for g in hooks[event]:
            hs = g.get("hooks", [])
            mine = [h for h in hs if _ours(h)]
            if mine:
                g = {**g, "hooks": [h for h in hs if not _ours(h)]}
                if not g["hooks"]:
                    continue
            kept.append(g)
        if kept or not any(_ours(h) for g in hooks[event] for h in g.get("hooks", [])):
            hooks[event] = kept
        else:
            del hooks[event]
    if "hooks" in new and not new["hooks"] and isinstance(data, dict) and data.get("hooks"):
        del new["hooks"]
    return new


def claude_merge(data: Any, exe: Any) -> dict[str, Any]:
    """A copy with our two handlers added (stale ones of ours removed first); other hooks are untouched."""
    if claude_status(data, exe) == "stale":
        new = claude_remove(data)
    else:
        new = copy.deepcopy(data if data is not None else {})
    hooks = _groups(new)
    new["hooks"] = hooks
    for event, matcher in EVENTS:
        if not _has(hooks, event, matcher, exe):
            group: dict[str, Any] = {"matcher": matcher} if matcher else {}
            group["hooks"] = [_handler(exe)]
            hooks.setdefault(event, []).append(group)
    return new


NOT_FINITE = ("Claude Code settings hold a number that is not finite (NaN, Infinity, or one too large such as "
              "1e400), which Claude Code cannot read back; fix it by hand first")


def _finite(s: str) -> float:
    v = float(s)
    if v != v or v in (float("inf"), float("-inf")):
        raise Refused(NOT_FINITE)
    return v


def _no_constant(name: str) -> Any:
    raise Refused(NOT_FINITE)


def _strict_json(text: str) -> Any:
    return json.loads(text, parse_float=_finite, parse_constant=_no_constant)


def _load_json(text: str | None) -> Any:
    if text is None or not text.strip():
        return {}
    try:
        return _strict_json(text)
    except ValueError as e:
        msg = getattr(e, "msg", str(e))
        raise Refused(f"Claude Code settings are not valid JSON ({msg}, line {getattr(e, 'lineno', '?')})") from None


def _dump_json(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


# --- codex config.toml -------------------------------------------------------------------------------------------
def _toml(text: str | None) -> dict[str, Any]:
    try:
        return tomllib.loads(text or "")
    except tomllib.TOMLDecodeError as e:
        raise Refused(f"the codex config is not valid TOML ({e})") from None


def _ours_notify(v: Any) -> bool:
    return _ours_argv(v, "codex")


def codex_status(text: str | None, exe: Any) -> str:
    """installed | missing | stale (ours, another path) | foreign (someone else's notify)."""
    try:
        data = _toml(text)
    except Refused:
        return "missing"
    if "notify" not in data:
        return "missing"
    if data["notify"] == codex_argv(exe):
        return "installed"
    return "stale" if _ours_notify(data["notify"]) else "foreign"


_NOTIFY_LINE = re.compile(r"^notify\s*=\s*\[[^\n]*\][ \t]*(?:#[^\n]*)?$")


def _drop_our_lines(text: str) -> str:
    """Our comment + notify line, and the one blank line install put after them (so install then uninstall gives
    back the same bytes)."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    skip_blank = False
    for ln in lines:
        s = ln.strip()
        if skip_blank:
            skip_blank = False
            if not s:
                continue
        if _NOTIFY_LINE.match(s):
            try:
                if _ours_notify(tomllib.loads(s).get("notify")):
                    if out and out[-1].strip() == CODEX_COMMENT:
                        out.pop()
                        skip_blank = bool(out)  # install adds a blank line only when something came before
                    continue
            except tomllib.TOMLDecodeError:
                pass
        out.append(ln)
    return "".join(out)


def codex_remove(text: str | None) -> str:
    before = _toml(text)
    if not _ours_notify(before.get("notify")):
        return text or ""
    new = _drop_our_lines(text or "")
    want = {k: v for k, v in before.items() if k != "notify"}
    if _toml(new) != want:
        raise Refused("jarvis's notify line in the codex config is not on one line of its own; remove it by hand")
    return new


def codex_insert(text: str | None, exe: Any) -> str:
    """Our notify line placed before the first [table] (verified by parsing: the result must mean exactly what the
    file meant, plus `notify`). A notify that is not ours is never replaced."""
    text = text or ""
    before = _toml(text)
    status = codex_status(text, exe)
    if status == "installed":
        return text
    if status == "foreign":
        raise Refused("the codex config already has a `notify` that is not jarvis's; codex runs only one. Combine "
                      f"them by hand (e.g. a script that calls both), with: {codex_line(exe)}")
    if status == "stale":
        text = codex_remove(text)
        before = _toml(text)
    want = {**before, "notify": codex_argv(exe)}
    block = f"{CODEX_COMMENT}\n{codex_line(exe)}\n"
    lines = text.splitlines(keepends=True)
    spots = [i for i, ln in enumerate(lines) if ln.lstrip().startswith("[")] + [len(lines)]
    for i in spots:
        while 0 < i < len(lines) and lines[i - 1].lstrip().startswith("#"):
            i -= 1  # a table's leading comment stays with its [header]: insert above the comment block
        head = "".join(lines[:i])
        if head and not head.endswith("\n"):
            head += "\n"
        new = head + block + ("\n" if i < len(lines) and head.strip() else "") + "".join(lines[i:])
        try:
            if tomllib.loads(new) == want:
                return new
        except tomllib.TOMLDecodeError:
            continue
    raise Refused(f"could not place the notify line safely in the codex config; add it by hand: {codex_line(exe)}")


# --- safe writing ------------------------------------------------------------------------------------------------
def _stamp(clock: Callable[[], float]) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(clock()))


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _check_target(path: Path) -> os.stat_result | None:
    st = _lstat(path)
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise Refused(f"{path} is a symlink; edit the file it points to by hand")
        if not stat.S_ISREG(st.st_mode):
            raise Refused(f"{path} is not a regular file")
        if st.st_uid != _uid():
            raise Refused(f"{path} is not yours")
    try:
        pst = os.stat(path.parent)
    except FileNotFoundError:
        raise Refused(f"{path.parent} does not exist (is the app installed?); nothing was created") from None
    if not stat.S_ISDIR(pst.st_mode) or pst.st_uid != _uid():
        raise Refused(f"{path.parent} is not a folder of yours")
    return st


def _read_bytes(path: Path) -> bytes | None:
    """The file's exact bytes (None: it does not exist), after the symlink/owner checks."""
    st = _check_target(path)
    if st is None:
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        data = f.read(4 * 1024 * 1024 + 1)
    if len(data) > 4 * 1024 * 1024:
        raise Refused(f"{path} is too big to edit safely")
    return data


def _decode(data: bytes | None, path: Path) -> str | None:
    if data is None:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused(f"{path} is not UTF-8 text") from None


def _read(path: Path) -> str | None:
    return _decode(_read_bytes(path), path)


def _unchanged(path: Path, expect: bytes | None) -> None:
    """The file still holds exactly what we read (or is still absent); else nothing may be written. Claude Code saves
    settings.json itself (e.g. when you allow a tool), and that change must never be lost."""
    try:
        now = _read_bytes(path)
    except FileNotFoundError:
        now = None
    if now != expect:
        raise Refused(f"{path} changed while jarvis was editing it (another program saved it); nothing was "
                      "written, run the command again")


def _write_new(path: Path, data: bytes, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def safe_write(path: Path, text: str, valid: Callable[[str], bool], clock: Callable[[], float] = time.time, *,
               expect: bytes | None) -> Path | None:
    """Back up, write a temp file, check it, replace atomically, check again (restoring the backup if that fails).
    `expect`: the exact bytes the new text was computed from (None: the file did not exist); if the file holds
    anything else now, nothing is written. Returns the backup's path (None: there was no file before)."""
    st = _check_target(path)
    if not valid(text):
        raise Refused(f"the new {path.name} did not validate; nothing was written")
    _unchanged(path, expect)
    old = expect
    backup = None
    if st is not None and old is not None:
        base = f"{path.name}.jarvis-bak-{_stamp(clock)}"
        for n in range(100):
            backup = path.with_name(base if n == 0 else f"{base}-{n}")
            if _lstat(backup) is None:
                break
        assert backup is not None  # noqa: S101
        _write_new(backup, old, 0o600)
    tmp = path.with_name(f".{path.name}.jarvis-tmp-{os.getpid()}")
    if _lstat(tmp) is not None:
        os.unlink(tmp)
    _write_new(tmp, text.encode("utf-8"), stat.S_IMODE(st.st_mode) if st is not None else 0o600)
    try:
        _unchanged(path, expect)  # once more, right before the swap
    except Refused:
        os.unlink(tmp)
        raise
    os.replace(tmp, path)
    after = _read(path)
    if after is None or not valid(after):
        if old is not None:
            _write_new(tmp, old, stat.S_IMODE(st.st_mode))  # type: ignore[union-attr]
            os.replace(tmp, path)
        raise Refused(f"{path} did not read back correctly; the backup was restored")
    return backup


def _valid_json(t: str) -> bool:
    try:
        _strict_json(t)
    except (ValueError, Refused):
        return False
    return True


def _valid_toml(t: str) -> bool:
    try:
        tomllib.loads(t)
    except tomllib.TOMLDecodeError:
        return False
    return True


# --- the command -------------------------------------------------------------------------------------------------
WORDS = {"installed": "installed", "missing": "not installed", "stale": "installed for another jarvis (path differs)",
         "partial": "partly installed (only some events)",
         "foreign": "not installed (a different notify is set)"}  # fmt: skip


def statuses(claude_path: Path | None = None, codex_path: Path | None = None, exe: Any = None) -> tuple[str, str]:
    """(claude, codex) status words, read-only; "unreadable: why" when a file cannot be read."""
    exe = exe or default_exe()
    cp, xp = claude_path or CLAUDE_SETTINGS, codex_path or CODEX_CONFIG
    try:
        c = claude_status(_load_json(_read(cp)), exe)
    except (Refused, OSError) as e:
        c = f"unreadable: {e}"
    try:
        text = _read(xp)
        _toml(text)  # invalid TOML is "unreadable", not "not installed"
        x = codex_status(text, exe)
    except (Refused, OSError) as e:
        x = f"unreadable: {e}"
    return c, x


def doctor_line(claude_path: Path | None = None, codex_path: Path | None = None) -> str:
    try:
        c, x = statuses(claude_path, codex_path)
    except Refused as e:
        return f"alerts: cannot check the hooks ({e})"
    line = f"alerts: Claude Code hooks {WORDS.get(c, c)}, codex notify {WORDS.get(x, x)}"
    if c != "installed" or x != "installed":
        line += "; to set them up run: jarvis hooks install (prints what it adds; --write applies it)"
    from .alerts import alerts_disabled

    if alerts_disabled():
        line += "; alerts are off (JARVIS_ALERTS=off)"
    return line


def run(action: str, write: bool = False, claude_path: Path | None = None, codex_path: Path | None = None,
        exe: Any = None, out: Callable[[str], None] = print, clock: Callable[[], float] = time.time) -> int:
    cp, xp = claude_path or CLAUDE_SETTINGS, codex_path or CODEX_CONFIG
    exe = exe if exe is not None else default_exe()
    try:
        _check_exe(exe)
    except Refused as e:
        out(f"nothing changed: {e}")
        return 1
    if action == "install" and not os.path.exists(str(exe)):
        out(f"note: {exe} does not exist; run this as .venv/bin/jarvis from the venv you listen with")
    if action == "status":
        c, x = statuses(cp, xp, exe)
        out(f"Claude Code hooks ({cp}): {WORDS.get(c, c)}")
        out(f"codex notify ({xp}): {WORDS.get(x, x)}")
        if c != "installed" or x != "installed":
            out("set them up: jarvis hooks install   (prints what it adds; --write applies it)")
        return 0
    rc = 0
    for name, path, step in (("Claude Code", cp, _claude_step), ("codex", xp, _codex_step)):
        try:
            step(action, write, path, exe, out, clock)
        except (Refused, OSError) as e:
            rc = 1
            out(f"{name}: not changed: {e}")
    if not write:
        out(f"Nothing was changed. To let jarvis do it (a timestamped backup is made first): jarvis hooks {action} "
            "--write")
    return rc


def _claude_step(action: str, write: bool, path: Path, exe: Any, out: Callable[[str], None],
                 clock: Callable[[], float]) -> None:
    raw = _read_bytes(path)
    data = _load_json(_decode(raw, path))
    status = claude_status(data, exe)
    if action == "install":
        new = claude_merge(data, exe)
        if status == "installed":
            out(f"Claude Code: already installed in {path}")
            return
        if not write:
            if status == "stale":
                out("Claude Code: remove the old jarvis notify-hook entries (another jarvis path) from "
                    f"{path}, then merge this in (your other hooks stay as they are):")
            else:
                out(f"Claude Code: merge this into {path} (your other hooks stay as they are):")
            snip = claude_snippet(exe)
            if status in ("partial", "stale"):  # only what this path lacks: the rest would be added twice
                hs = _groups(data)
                snip["hooks"] = {e: g for e, g in snip["hooks"].items()
                                 if not _has(hs, e, dict(EVENTS)[e], exe)}  # fmt: skip
            out(json.dumps(snip, indent=2))
            return
    else:
        if status == "missing":
            out(f"Claude Code: not installed in {path}; nothing to remove")
            return
        new = claude_remove(data)
        if not write:
            out(f"Claude Code: would remove jarvis's notify-hook entries from {path} (nothing else)")
            return
    bak = safe_write(path, _dump_json(new), _valid_json, clock, expect=raw)
    out(f"Claude Code: {'installed in' if action == 'install' else 'removed from'} {path}"
        + (f" (backup: {bak})" if bak else ""))


def _codex_step(action: str, write: bool, path: Path, exe: Any, out: Callable[[str], None],
                clock: Callable[[], float]) -> None:
    raw = _read_bytes(path)
    text = _decode(raw, path)
    status = codex_status(text, exe)
    if action == "install":
        if status == "installed":
            out(f"codex: already installed in {path}")
            return
        if not write:
            if status == "foreign":
                out(f"codex: {path} already has a different `notify` (codex runs only one); combine them by hand:")
            elif status == "stale":
                out(f"codex: replace the old jarvis notify line (another jarvis path) in {path} with:")
            else:
                out(f"codex: add this line to {path}, near the top, before the first [table]:")
            out(codex_line(exe))
            return
        new = codex_insert(text, exe)
    else:
        if status in ("missing", "foreign"):
            out(f"codex: not installed in {path}; nothing to remove")
            return
        if not write:
            out(f"codex: would remove jarvis's notify line from {path} (nothing else)")
            return
        new = codex_remove(text)
    bak = safe_write(path, new, _valid_toml, clock, expect=raw)
    out(f"codex: {'installed in' if action == 'install' else 'removed from'} {path}"
        + (f" (backup: {bak})" if bak else ""))


def hooks_cli(args: list[str]) -> int:
    """jarvis hooks status | install [--write] | uninstall [--write]"""
    write = "--write" in args
    rest = [a for a in args if a != "--write"]
    if len(rest) != 1 or rest[0] not in ("status", "install", "uninstall") or (write and rest[0] == "status"):
        print("usage: jarvis hooks status | install [--write] | uninstall [--write]\n"
              "  install/uninstall only print what they would change; --write changes the files (backup first)")
        return 2
    return run(rest[0], write=write)
