#!/bin/bash
# Runs INSIDE the e2e container: Xvfb + openbox + a session bus with the AT-SPI registry, then the given command.
#   linux_e2e_session.sh pytest tests/linux ...
set -u
export DISPLAY=:99
Xvfb :99 -screen 0 1280x800x24 -nolisten tcp >/tmp/xvfb.log 2>&1 &
for _ in $(seq 50); do xdpyinfo >/dev/null 2>&1 && break; sleep 0.1; done
xdpyinfo >/dev/null 2>&1 || { echo "Xvfb did not start"; cat /tmp/xvfb.log; exit 99; }
exec dbus-run-session -- bash -c '
  /usr/libexec/at-spi-bus-launcher --launch-immediately >/tmp/atspi.log 2>&1 &
  for _ in $(seq 50); do gdbus call --session --dest org.a11y.Bus --object-path /org/a11y/bus \
      --method org.a11y.Bus.GetAddress >/dev/null 2>&1 && break; sleep 0.1; done
  openbox >/tmp/openbox.log 2>&1 &
  for _ in $(seq 50); do wmctrl -m >/dev/null 2>&1 && break; sleep 0.1; done
  export JARVIS_LINUX_E2E=1
  "$@"
' _ "$@"
