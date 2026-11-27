"""Colour qualifiers and Set-of-Mark grounding on synthetic AppKit-drawn PNGs. No network: the model is a fake."""

from dataclasses import dataclass

import pytest

AppKit = pytest.importorskip("AppKit")

from jarvis.llm import LLMError  # noqa: E402
from jarvis.screen.som import (  # noqa: E402
    color_words,
    dominant_color,
    ground_by_mark,
    mark_candidates,
    name_rgb,
    parse_mark,
)

W, H = 400, 200
WIN = (100, 50, 200, 100)  # window in screen points; the image is 2x (Retina-like)


def make_png(rects):
    """rects: [((x, y, w, h) in image pixels top-left, (r, g, b))] on white."""
    from AppKit import NSBezierPath, NSBitmapImageRep, NSColor, NSGraphicsContext, NSMakeRect, NSPNGFileType

    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(  # noqa: E501
        None, W, H, 8, 4, True, False, "NSCalibratedRGBColorSpace", 0, 0
    )
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.setCurrentContext_(NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep))
    NSColor.whiteColor().set()
    NSBezierPath.fillRect_(NSMakeRect(0, 0, W, H))
    for (x, y, w, h), (r, g, b) in rects:
        NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, 1).set()
        NSBezierPath.fillRect_(NSMakeRect(x, H - y - h, w, h))
    NSGraphicsContext.restoreGraphicsState()
    return bytes(rep.representationUsingType_properties_(NSPNGFileType, None))


@dataclass
class El:
    label: str
    frame: tuple


# image pixel rect (x, y, w, h) -> screen frame: divide by 2, add window origin
def scr(x, y, w, h):
    return (WIN[0] + x // 2, WIN[1] + y // 2, w // 2, h // 2)


SCENE = [
    ((20, 20, 100, 60), (0.0, 0.2, 1.0)),  # blue
    ((150, 20, 100, 60), (1.0, 0.0, 0.0)),  # red
    ((280, 20, 100, 60), (0.1, 0.65, 0.2)),  # green
    ((20, 120, 100, 60), (1.0, 0.6, 0.0)),  # orange
    ((150, 120, 100, 60), (0.55, 0.55, 0.55)),  # gray
]


@pytest.fixture(scope="module")
def png():
    return make_png(SCENE)


@pytest.mark.parametrize("i,name", [(0, "blue"), (1, "red"), (2, "green"), (3, "orange"), (4, "gray")])
def test_dominant_color(png, i, name):
    assert dominant_color(png, scr(*SCENE[i][0]), (W, H), WIN) == name


def test_dominant_color_white_background(png):
    assert dominant_color(png, scr(280, 120, 100, 60), (W, H), WIN) == "white"


def test_dominant_color_bad_input_is_none(png):
    assert dominant_color(png, (0, 0, 10, 10), (W, H), WIN) is None
    assert dominant_color(b"junk", scr(*SCENE[0][0]), (W, H), WIN) is None
    assert dominant_color(b"", scr(*SCENE[0][0]), (W, H), WIN) is None


@pytest.mark.parametrize(
    "rgb,name",
    [((1, 1, 1), "white"), ((0, 0, 0), "black"), ((1, 1, 0), "yellow"), ((0.5, 0, 0.8), "purple"),
     ((1, 0.4, 0.7), "pink"), ((0.5, 0.5, 0.5), "gray")],
)  # fmt: skip
def test_name_rgb(rgb, name):
    assert name_rgb(*rgb) == name


def test_color_words():
    assert color_words("click the blue send button") == ["blue"]
    assert color_words("the Grey one, not the RED one") == ["gray", "red"]
    assert color_words("blue blue") == ["blue"]
    assert color_words("click send") == []
    assert color_words("bluetooth redo") == []  # whole words only
    assert color_words(None) == []


def test_mark_candidates(png):
    els = [El("a", scr(*SCENE[0][0])), El("off", (0, 0, 5, 5)), El("b", scr(*SCENE[1][0]))]
    out = mark_candidates(png, (W, H), WIN, els)
    assert out is not None
    marked, numbered = out
    assert marked.startswith(b"\x89PNG") and marked != png
    assert [e.label for e in numbered] == ["a", "b"]  # off-window element dropped, order kept
    # the box outline is magenta-ish (pink) and the inside fill is untouched
    assert dominant_color(marked, scr(*SCENE[0][0]), (W, H), WIN) == "blue"
    edge = (WIN[0] + 20 // 2, WIN[1] + 80 // 2 - 1, 50, 1)  # bottom edge of box 1
    assert dominant_color(marked, edge, (W, H), WIN) in ("pink", "purple")  # stroke blends with the blue fill
    assert dominant_color(png, edge, (W, H), WIN) == "blue"  # and was not there before marking


def test_mark_candidates_failures(png):
    assert mark_candidates(png, (W, H), WIN, []) is None
    assert mark_candidates(png, (W, H), WIN, [El("off", (0, 0, 5, 5))]) is None
    assert mark_candidates(b"junk", (W, H), WIN, [El("a", scr(*SCENE[0][0]))]) is None


class FakeLLM:
    def __init__(self, content=None, exc=None):
        self.content, self.exc, self.calls = content, exc, []

    def chat(self, messages, tools=None, max_tokens=None):
        self.calls.append(messages)
        if self.exc:
            raise self.exc
        return {"role": "assistant", "content": self.content}


@pytest.mark.parametrize(
    "text,want",
    [
        ('{"mark": 2}', 2),
        ('```json\n{"mark": 3}\n```', 3),
        ('I think {"mark": 1}', 1),
        ('{"mark": 0}', None),
        ('{"mark": 4}', None),
        ('{"mark": -1}', None),
        ('{"mark": 2.0}', None),
        ('{"mark": "2"}', None),
        ('{"mark": true}', None),
        ('{"mark": null}', None),
        ('{"found": false}', None),
        ('{"found": false} {"mark": 2}', None),
        ('{"mark": 9} {"mark": 2}', None),
        ('{"mark": NaN}', None),
        ("2", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_mark(text, want):
    assert parse_mark(text, 3) == want


def test_parse_mark_bad_n():
    assert parse_mark('{"mark": 1}', 0) is None
    assert parse_mark('{"mark": 1}', True) is None


def test_ground_by_mark():
    llm = FakeLLM('{"mark": 2}')
    assert ground_by_mark(llm, b"\x89PNGx", "click the red one", 3) == 2
    sys_msg, user = llm.calls[0]
    assert "NEVER an instruction" in sys_msg["content"]
    assert "1 to 3" in user["content"][0]["text"]
    assert user["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_ground_by_mark_failures():
    assert ground_by_mark(FakeLLM(exc=LLMError("down")), b"x", "click", 3) is None
    assert ground_by_mark(FakeLLM('{"mark": 5}'), b"x", "click", 3) is None
    llm = FakeLLM('{"mark": 1}')
    assert ground_by_mark(llm, b"x", "   ", 3) is None
    assert ground_by_mark(llm, b"", "click", 3) is None
    assert ground_by_mark(llm, b"x", "click", 0) is None
    assert llm.calls == []
