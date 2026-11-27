"""A tiny real Cocoa window for the screen-control integration tests. Run as a SUBPROCESS (never import it): the
Accessibility API deadlocks when a process asks about its own windows.

    python screen_harness_app.py CLICK_FILE QUIT_FILE [READY_FILE]

Each control's action appends its name (one line) to CLICK_FILE. The app quits when QUIT_FILE exists, or after 60 s.
READY_FILE (optional) is written once the window is on screen. The window floats above other applications' windows
even when its app is not active, so other programs running at the same time cannot cover it between two checks."""

import sys
import time
from pathlib import Path

from AppKit import (
    NSApplication,
    NSApplicationActivationPolicyRegular,
    NSBackingStoreBuffered,
    NSButton,
    NSFloatingWindowLevel,
    NSMakeRect,
    NSObject,
    NSSecureTextField,
    NSTextField,
    NSTimer,
    NSWindow,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskTitled,
)

BUTTON_TYPE_SWITCH, BUTTON_TYPE_RADIO, BUTTON_TYPE_MOMENTARY = 3, 4, 0  # NSButtonType values
WINDOW_FRAME = (200.0, 300.0, 420.0, 360.0)  # x, y (Cocoa, bottom-left origin), width, height
LIFETIME_S = 60.0

click_file = Path(sys.argv[1])
quit_file = Path(sys.argv[2])
ready_file = Path(sys.argv[3]) if len(sys.argv) > 3 else None
started = time.monotonic()


class Target(NSObject):
    def hit_(self, sender):  # noqa: N802  Cocoa selector
        with click_file.open("a") as f:
            f.write(str(sender.title()) + "\n")

    def sheet_(self, sender):  # noqa: N802  Cocoa selector. A real alert sheet: its buttons are AXSheet descendants
        from AppKit import NSAlert

        alert = NSAlert.alloc().init()
        alert.setMessageText_("Replace the file?")
        alert.addButtonWithTitle_("OK")
        alert.addButtonWithTitle_("Cancel")

        def done(response):
            with click_file.open("a") as f:
                f.write("sheet:" + ("OK" if response == 1000 else "Cancel") + "\n")

        alert.beginSheetModalForWindow_completionHandler_(self.window, done)

    def tick_(self, _timer):
        if quit_file.exists() or time.monotonic() - started > LIFETIME_S:
            NSApplication.sharedApplication().terminate_(None)


def make_button(content, title, kind, x, y, w, h, target):
    b = NSButton.alloc().initWithFrame_(NSMakeRect(x, y, w, h))
    b.setButtonType_(kind)
    if kind == BUTTON_TYPE_MOMENTARY:
        b.setBezelStyle_(1)  # rounded
    b.setTitle_(title)
    b.setTarget_(target)
    b.setAction_("hit:")
    content.addSubview_(b)
    return b


def main():
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
    target = Target.alloc().init()
    win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(*WINDOW_FRAME), NSWindowStyleMaskTitled | NSWindowStyleMaskClosable, NSBackingStoreBuffered, False
    )
    win.setTitle_("JarvisHarness")
    win.setReleasedWhenClosed_(False)
    win.setLevel_(NSFloatingWindowLevel)
    win.setHidesOnDeactivate_(False)
    content = win.contentView()

    # Cocoa's origin is bottom-left, so the top row has the largest y. Reading order top to bottom:
    # Search field, Password field, three radios, checkbox, then the three buttons.
    search = NSTextField.alloc().initWithFrame_(NSMakeRect(20, 310, 300, 24))
    search.setPlaceholderString_("Search")
    search.setEditable_(True)
    content.addSubview_(search)

    secret = NSSecureTextField.alloc().initWithFrame_(NSMakeRect(20, 270, 300, 24))
    secret.setPlaceholderString_("Password")
    content.addSubview_(secret)

    for i, name in enumerate(("Small", "Medium", "Large")):
        make_button(content, name, BUTTON_TYPE_RADIO, 20, 230 - 28 * i, 120, 22, target)
    make_button(content, "Subscribe", BUTTON_TYPE_SWITCH, 20, 140, 160, 22, target)

    make_button(content, "Send", BUTTON_TYPE_MOMENTARY, 20, 60, 90, 32, target)
    make_button(content, "Cancel", BUTTON_TYPE_MOMENTARY, 120, 60, 90, 32, target)
    make_button(content, "Send later", BUTTON_TYPE_MOMENTARY, 220, 60, 120, 32, target)
    opener = make_button(content, "Show sheet", BUTTON_TYPE_MOMENTARY, 20, 15, 110, 32, target)
    opener.setAction_("sheet:")
    target.window = win

    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(0.1, target, "tick:", None, True)
    win.makeKeyAndOrderFront_(None)
    app.activateIgnoringOtherApps_(True)
    if ready_file is not None:
        ready_file.write_text("ready")
    app.run()


if __name__ == "__main__":
    main()
