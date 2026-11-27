"""Linux backends (X11 and XWayland through xdotool/wmctrl, Wayland input through ydotool, AT-SPI for screen control).

Nothing here is imported on macOS. Every external program is run as a fixed argv list (never through a shell), and
untrusted text (window titles, URLs, app names) is only ever passed after `--` or as stdin, or validated first, so it
can never be parsed as an option. See platform.py for how a backend is chosen.
"""
