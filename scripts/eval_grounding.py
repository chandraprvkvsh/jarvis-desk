"""Measure screenshot grounding against the configured model, on synthetic AppKit-drawn UIs (macOS only).

    .venv/bin/python scripts/eval_grounding.py --n 20 --seed 1 [--effort none|low] [--save DIR]

Each scene has 3-6 coloured buttons, a checkbox list or a radio list at seeded random positions and a spoken-style
command. A hit means the returned SCREEN point lies inside the true element rectangle. The scene is placed in a
window with a non-zero origin so the normalised-to-screen conversion is exercised too. Synthetic flat widgets are
easier than real apps: treat the accuracy as an upper bound, not a promise."""

from __future__ import annotations

import argparse
import dataclasses
import random
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from AppKit import (  # noqa: E402
    NSBezierPath,
    NSBitmapImageRep,
    NSColor,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSGraphicsContext,
    NSMakeRect,
    NSPNGFileType,
    NSString,
)

from jarvis.config import load_config  # noqa: E402
from jarvis.llm import LLMClient  # noqa: E402
from jarvis.screen.vision import ground  # noqa: E402

W, H = 800, 480
ORIGIN = (137, 61)  # the window's screen position: deliberately not (0, 0)
COLOURS = {
    "blue": (NSColor.blueColor, NSColor.whiteColor),
    "green": (lambda: NSColor.colorWithSRGBRed_green_blue_alpha_(0.1, 0.65, 0.2, 1), NSColor.whiteColor),
    "red": (NSColor.redColor, NSColor.whiteColor),
    "orange": (NSColor.orangeColor, NSColor.blackColor),
    "purple": (NSColor.purpleColor, NSColor.whiteColor),
    "gray": (NSColor.lightGrayColor, NSColor.blackColor),
}
BUTTON_LABELS = ["Send", "Cancel", "Save", "Open", "Next", "Back", "Apply", "Reset", "Help", "Done", "Upload", "Skip"]
OPTION_LABELS = ["Email", "Phone", "Post", "Chat", "Fax", "Video", "Text", "Letter"]
ORDINALS = ["first", "second", "third", "fourth", "fifth"]


@dataclasses.dataclass
class Scene:
    png: bytes
    command: str
    rect: tuple[int, int, int, int]  # x, y, w, h inside the image, top-left origin
    kind: str


def _text(s: str, x: float, y: float, size: float, colour) -> None:
    NSString.stringWithString_(s).drawAtPoint_withAttributes_(
        (x, H - y - size * 1.25),  # AppKit is bottom-up: flip the top-left y
        {NSFontAttributeName: NSFont.systemFontOfSize_(size), NSForegroundColorAttributeName: colour},
    )


def _rect(x, y, w, h):
    return NSMakeRect(x, H - y - h, w, h)


def _draw_button(r, label, fill, fg):
    x, y, w, h = r
    fill().set()
    NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(_rect(x, y, w, h), 8, 8).fill()
    size = NSString.stringWithString_(label).sizeWithAttributes_({NSFontAttributeName: NSFont.systemFontOfSize_(22)})
    _text(label, x + (w - size.width) / 2, y + (h - 22 * 1.25) / 2, 22, fg())


def _draw_option(r, label, round_):
    x, y, w, h = r
    NSColor.blackColor().set()
    box = _rect(x, y + (h - 24) / 2, 24, 24)
    path = NSBezierPath.bezierPathWithOvalInRect_(box) if round_ else NSBezierPath.bezierPathWithRect_(box)
    path.setLineWidth_(2)
    path.stroke()
    _text(label, x + 36, y + (h - 24 * 1.25) / 2, 24, NSColor.blackColor())


def make_scene(rng: random.Random) -> Scene:
    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(  # noqa: E501
        None, W, H, 8, 4, True, False, "NSCalibratedRGBColorSpace", 0, 0
    )
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.setCurrentContext_(NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep))
    NSColor.whiteColor().set()
    NSBezierPath.fillRect_(NSMakeRect(0, 0, W, H))
    kind = rng.choice(["buttons", "buttons", "checkboxes", "radios"])
    if kind == "buttons":
        n = rng.randint(3, 6)
        cells = rng.sample([(c, r) for c in range(3) for r in range(3)], n)  # no overlaps: one button per grid cell
        colours = rng.sample(list(COLOURS), n)
        labels = rng.sample(BUTTON_LABELS, n)
        rects = []
        for (c, r), col, lab in zip(cells, colours, labels, strict=True):
            bw, bh = rng.randint(130, 190), rng.randint(46, 64)
            x = c * (W // 3) + rng.randint(10, W // 3 - bw - 10)
            y = r * (H // 3) + rng.randint(10, H // 3 - bh - 10)
            fill, fg = COLOURS[col]
            _draw_button((x, y, bw, bh), lab, fill, fg)
            rects.append(((x, y, bw, bh), col, lab))
        rect, col, lab = rng.choice(rects)
        command = rng.choice(
            [f"click the {col} {lab} button", f"press {lab.lower()}", f"click {lab.lower()}", f"click the {col} one"]
        )
    else:
        n = rng.randint(3, 5)
        round_ = kind == "radios"
        labels = rng.sample(OPTION_LABELS, n)
        x0, y0 = rng.randint(30, W - 330), rng.randint(20, H - n * 60 - 20)
        rects = []
        for i, lab in enumerate(labels):
            r = (x0, y0 + i * 60, 300, 44)
            _draw_option(r, lab, round_)
            rects.append((r, ORDINALS[i], lab))
        r, ordinal, lab = rng.choice(rects)
        word = "radio button" if round_ else "checkbox"
        command = rng.choice(
            [f"select the {ordinal} option", f"click {lab.lower()}", f"tick the {lab.lower()} {word}"]
            if not round_
            else [f"select the {ordinal} option", f"choose {lab.lower()}", f"pick the {lab.lower()} {word}"]
        )
        rect = r
    NSGraphicsContext.restoreGraphicsState()
    png = bytes(rep.representationUsingType_properties_(NSPNGFileType, None))
    return Scene(png, command, rect, kind)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--effort", default=None, help="reasoning_effort override (none, low, ...); default: config")
    ap.add_argument("--save", type=Path, default=None, help="directory to keep the generated PNGs in")
    args = ap.parse_args()
    cfg = load_config()
    if args.effort is not None:
        cfg = dataclasses.replace(cfg, reasoning_effort=None if args.effort == "off" else args.effort)
    llm = LLMClient(cfg)
    if args.save:
        args.save.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)  # noqa: S311  # a test-scene generator, not security
    frame = (*ORIGIN, W, H)  # the window is drawn 1:1, so frame size == image size
    hits, lat, fails = 0, [], []
    by_kind: dict[str, list[bool]] = {}
    print(f"model={cfg.model} reasoning_effort={cfg.reasoning_effort} n={args.n} seed={args.seed}")
    for i in range(args.n):
        sc = make_scene(rng)
        if args.save:
            (args.save / f"scene{i:02d}.png").write_bytes(sc.png)
        t = time.monotonic()
        g = ground(llm, sc.png, (W, H), sc.command, frame)
        dt = time.monotonic() - t
        x, y, w, h = sc.rect
        ok = g is not None and ORIGIN[0] + x <= g.x <= ORIGIN[0] + x + w and ORIGIN[1] + y <= g.y <= ORIGIN[1] + y + h
        hits += ok
        lat.append(dt)
        by_kind.setdefault(sc.kind, []).append(ok)
        got = "no answer" if g is None else f"image ({g.x - ORIGIN[0]},{g.y - ORIGIN[1]}) label={g.label!r}"
        print(f"{i:2d} {'HIT ' if ok else 'MISS'} {dt:5.1f}s {sc.kind:10s} {sc.command!r}")
        if not ok:
            fails.append(f"  #{i} {sc.command!r}: wanted rect {sc.rect} in image, got {got}")
    print(f"\naccuracy {hits}/{args.n} = {hits / args.n:.0%}")
    for k, v in sorted(by_kind.items()):
        print(f"  {k:10s} {sum(v)}/{len(v)}")
    lat.sort()
    p90 = lat[int(0.9 * (len(lat) - 1))]
    print(f"latency s: median {statistics.median(lat):.1f}  p90 {p90:.1f}  max {lat[-1]:.1f}")
    if fails:
        print("failures:")
        print("\n".join(fails))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
