#!/bin/bash
# Start jarvis voice control at login (a per-user launchd agent). Nothing is installed unless you run `install`.
#
#   scripts/login_agent.sh print       show the plist that would be written (changes nothing)
#   scripts/login_agent.sh install     write ~/Library/LaunchAgents/com.jarvis.listen.plist and load it
#   scripts/login_agent.sh status      is it loaded?
#   scripts/login_agent.sh uninstall   unload it and delete the plist
#
# PERMISSIONS: macOS gives Microphone and Accessibility to the program that launches the listener. A launchd job runs the
# virtualenv's Python directly, so grant THAT binary both permissions (System Settings > Privacy & Security), or
# listening starts but hears nothing / cannot click. The path is printed by `status`. Logs: ~/.local/state/jarvis/launchd.log
# (the listener prints command results and the text of ignored utterances to stdout, which launchd writes there, so
# treat the file as sensitive; the activity log under ~/.local/state/jarvis is separate and minimal, see the README).
set -euo pipefail

LABEL="com.jarvis.listen"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
AGENTS_DIR="${LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
PLIST="$AGENTS_DIR/$LABEL.plist"
LOG_DIR="$HOME/.local/state/jarvis"
PY="$ROOT/.venv/bin/python"

shopt -u patsub_replacement 2>/dev/null || true  # bash 5.2: a literal "&" in a replacement must stay literal

# Paths go into an XML plist: reject line breaks (they cannot be represented safely) and escape the XML specials.
for _v in "$ROOT" "$PY" "$LOG_DIR" "$LABEL"; do
  case "$_v" in
    *$'\n'* | *$'\r'*) echo "refusing: a path contains a line break" >&2; exit 1 ;;
  esac
done

xml() {
  local s=$1
  s=${s//&/&amp;}
  s=${s//</&lt;}
  s=${s//>/&gt;}
  s=${s//\"/&quot;}
  s=${s//\'/&apos;}
  printf '%s' "$s"
}

render() {
  cat <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$(xml "$LABEL")</string>
  <key>ProgramArguments</key>
  <array>
    <string>$(xml "$PY")</string>
    <string>-m</string>
    <string>jarvis.cli</string>
    <string>--listen</string>
  </array>
  <key>WorkingDirectory</key><string>$(xml "$ROOT")</string>
  <key>EnvironmentVariables</key>
  <dict><key>HF_HUB_DISABLE_TELEMETRY</key><string>1</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$(xml "$LOG_DIR")/launchd.log</string>
  <key>StandardErrorPath</key><string>$(xml "$LOG_DIR")/launchd.log</string>
</dict>
</plist>
PLIST
}

case "${1:-}" in
  print)
    render
    ;;
  install)
    [ -x "$PY" ] || { echo "no $PY: run 'uv sync --extra voice' first" >&2; exit 1; }
    mkdir -p "$AGENTS_DIR" "$LOG_DIR"
    chmod 700 "$LOG_DIR"
    render > "$PLIST"
    chmod 644 "$PLIST"
    if [ "${JARVIS_LOGIN_AGENT_NO_LAUNCHCTL:-}" != "1" ]; then
      launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
      launchctl bootstrap "gui/$(id -u)" "$PLIST"
    fi
    echo "installed $PLIST"
    echo "grant Microphone and Accessibility to: $(cd "$(dirname "$PY")" && pwd -P)/$(basename "$(readlink "$PY" 2>/dev/null || echo "$PY")")"
    ;;
  status)
    if [ -f "$PLIST" ]; then echo "plist: $PLIST"; else echo "not installed"; fi
    echo "python (needs Microphone + Accessibility): $PY"
    launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 && echo "loaded: yes" || echo "loaded: no"
    ;;
  uninstall)
    if [ "${JARVIS_LOGIN_AGENT_NO_LAUNCHCTL:-}" != "1" ]; then
      launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    fi
    rm -f "$PLIST"
    echo "removed $PLIST"
    ;;
  *)
    sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
