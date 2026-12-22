"""Pictures of one window for the vision tools (Phase 5, decisions D43-D45).

Platform-neutral and pure where it can be: the rectangle algebra that decides which pixels may
leave the computer, the masking, the scaling, the numbered marks of `desktop.find` and the strict
reading of its answer. Nothing here talks to Windows or to the network.

**The only module that imports Pillow.** Pillow is used only to *build and encode Ghost's own
pixels* (`Image.frombytes`, `Image.new`, `resize`, `ImageDraw`, the font built into Pillow). It
never opens or decodes an image file: that is where Pillow's past security holes were (D45). A test
reads the source of every module and fails if one calls Pillow's `open` or loads a font file.

Coordinates are physical pixels in virtual-desktop coordinates (`Rect`), as everywhere else.
"""

from __future__ import annotations

import io
import re
from collections.abc import Callable, Collection, Sequence

from PIL import Image, ImageDraw, ImageFont

from ghost.tools.desktop import ElementInfo, Rect, StackEntry

Picture = Image.Image

MAX_SIDE = 1280  # the longest side of a picture that is sent (the free tier is 7,000 tokens/minute)
MAX_MARKS = 50  # numbered candidates in one `desktop.find` picture
MIN_ELEMENT = 8  # a candidate is at least this many pixels wide and high
MIN_VISIBLE = 0.5  # ... and at least this much of it must be in the picture and not masked
# Groq accepts a base64 picture of at most 4 MB; base64 adds a third, so the PNG may be 3 MB.
MAX_PNG_BYTES = 3_000_000
_BLACK = (0, 0, 0)

_INTERACTIVE_TYPES = frozenset(
    {"Button", "CheckBox", "RadioButton", "ComboBox", "Edit", "Hyperlink", "ListItem", "MenuItem"}
    | {"TabItem", "TreeItem", "Slider", "SplitButton", "Spinner", "DataItem"}
)
_MARK_COLOURS = ((220, 0, 0), (0, 0, 220), (0, 140, 0), (200, 0, 200), (230, 110, 0), (0, 150, 170))
_WHOLE_NUMBER = re.compile(r"(0|[1-9][0-9]{0,3})", re.ASCII)


class PictureTooLarge(ValueError):
    """The encoded PNG is over the size the provider accepts."""


# --- rectangles ----------------------------------------------------------------------------


def intersect(a: Rect, b: Rect) -> Rect | None:
    r = Rect(
        left=max(a.left, b.left),
        top=max(a.top, b.top),
        right=min(a.right, b.right),
        bottom=min(a.bottom, b.bottom),
    )
    return None if r.empty else r


def subtract(a: Rect, cut: Rect) -> list[Rect]:
    """The parts of `a` that lie outside `cut`: up to four rectangles that do not overlap."""
    c = intersect(a, cut)
    if c is None:
        return [a]
    parts = [
        Rect(left=a.left, top=a.top, right=a.right, bottom=c.top),
        Rect(left=a.left, top=c.bottom, right=a.right, bottom=a.bottom),
        Rect(left=a.left, top=c.top, right=c.left, bottom=c.bottom),
        Rect(left=c.right, top=c.top, right=a.right, bottom=c.bottom),
    ]
    return [p for p in parts if not p.empty]


def keep_mask(stack: Sequence[StackEntry], target_pid: int, rect: Rect) -> list[Rect]:
    """The parts of `rect` that may be shown: every pixel goes to the window on top at that point,
    and it is kept only if that window belongs to process `target_pid` (the target itself, and its
    own menus, tooltips and dialogs). The result is a list of rectangles that do not overlap.

    `stack` is topmost first. Everything else is masked: another program lying on top, an overlay,
    and any part that no listed window covers (off the screen). A window whose owner is unknown
    has pid 0 and is never the target's (fail closed); so is a target pid of 0.
    """
    keep: list[Rect] = []
    remaining = [rect]
    for window in stack:
        if not remaining:
            break
        mine = target_pid != 0 and window.pid == target_pid
        still: list[Rect] = []
        for part in remaining:
            hit = intersect(part, window.rect)
            if hit is None:
                still.append(part)
                continue
            if mine:
                keep.append(hit)
            still.extend(subtract(part, hit))
        remaining = still
    return keep


def visible_fraction(r: Rect, keep: Sequence[Rect], blackout: Sequence[Rect]) -> float:
    """How much of `r` is in the picture and not black (0.0 to 1.0)."""
    if r.empty:
        return 0.0
    pieces = [p for k in keep if (p := intersect(r, k)) is not None]
    for b in blackout:
        pieces = [q for p in pieces for q in subtract(p, b)]
    return sum(p.width * p.height for p in pieces) / (r.width * r.height)


# --- masking, scaling, encoding ------------------------------------------------------------


def apply_mask(
    raw: bytes, grabbed: Rect, rect: Rect, keep: Sequence[Rect], blackout: Sequence[Rect]
) -> Picture:
    """The picture of `rect`: black everywhere except `keep`, and black again inside `blackout`.

    `raw` is what `grab(grabbed)` returned (RGB, `grabbed.width * grabbed.height * 3` bytes); the
    grab may be smaller than `rect` (the part on the screen), and what it does not cover stays
    black. Raises `ValueError` if `raw` does not have the size of `grabbed`.
    """
    if len(raw) != grabbed.width * grabbed.height * 3:
        raise ValueError("the pixels do not have the size of the area")
    shot = Image.frombytes("RGB", (grabbed.width, grabbed.height), raw)
    canvas = Image.new("RGB", (rect.width, rect.height), _BLACK)
    for k in keep:
        part = intersect(k, grabbed)
        part = intersect(part, rect) if part else None
        if part is None:
            continue
        cut = shot.crop(
            (
                part.left - grabbed.left,
                part.top - grabbed.top,
                part.right - grabbed.left,
                part.bottom - grabbed.top,
            )
        )
        canvas.paste(cut, (part.left - rect.left, part.top - rect.top))
    draw = ImageDraw.Draw(canvas)
    for b in blackout:
        draw.rectangle(
            (
                b.left - rect.left,
                b.top - rect.top,
                b.right - rect.left - 1,
                b.bottom - rect.top - 1,
            ),
            fill=_BLACK,
        )
    return canvas


def scale(img: Picture) -> tuple[Picture, float]:
    """`img` shrunk so that its longest side is at most `MAX_SIDE`, and the factor used (1.0 when
    it already fits: a picture is never enlarged)."""
    longest = max(img.size)
    if longest <= MAX_SIDE:
        return img, 1.0
    factor = MAX_SIDE / longest
    size = (max(1, round(img.width * factor)), max(1, round(img.height * factor)))
    return img.resize(size, Image.Resampling.LANCZOS), factor


def encode_png(img: Picture) -> bytes:
    """The exact bytes that are sent, and saved locally. Raises `PictureTooLarge`."""
    out = io.BytesIO()
    img.save(out, format="PNG")
    data = out.getvalue()
    if len(data) > MAX_PNG_BYTES:
        raise PictureTooLarge(f"the picture is {len(data)} bytes, over the {MAX_PNG_BYTES} limit")
    return data


def password_rects(nodes: Sequence[ElementInfo]) -> list[Rect]:
    """The areas of the password fields in a UI tree: they are blacked out, shown or not. An edit
    box whose `IsPassword` could not be read counts as one (A120): fail closed."""
    return [
        e.rect
        for e in nodes
        if (e.is_password or (e.password_unknown and e.control_type == "Edit")) and not e.rect.empty
    ]


# --- Set-of-Mark ---------------------------------------------------------------------------


def _interactive(e: ElementInfo) -> bool:
    acts = {"invoke", "toggle", "value"} & set(e.patterns)
    return e.control_type in _INTERACTIVE_TYPES or bool(acts)


def candidates(
    nodes: Sequence[ElementInfo],
    rect: Rect,
    keep: Sequence[Rect],
    blackout: Sequence[Rect],
    readable: Callable[[ElementInfo], bool],
) -> list[ElementInfo]:
    """The elements `desktop.find` may number, at most `MAX_MARKS`, interactive ones first (each
    group in tree order).

    An element is left out unless it is a real element (a reference, not the stub of an owned
    window; not the window itself), enabled, not a password field, readable by this caller,
    `MIN_ELEMENT` pixels wide and high where it is in the picture, and at least `MIN_VISIBLE` of
    that part is not masked. Nothing the model says can add to this list.
    """
    chosen: list[ElementInfo] = []
    for e in nodes:
        if not e.ref or e.owned_window is not None or e.depth == 0:
            continue
        if not e.enabled or e.is_password or not readable(e):
            continue
        shown = intersect(e.rect, rect)
        if shown is None or shown.width < MIN_ELEMENT or shown.height < MIN_ELEMENT:
            continue
        if visible_fraction(shown, keep, blackout) < MIN_VISIBLE:
            continue
        chosen.append(e)
    chosen.sort(key=lambda e: not _interactive(e))  # stable: tree order inside each group
    return chosen[:MAX_MARKS]


def draw_marks(img: Picture, marks: Sequence[tuple[int, Rect]], rect: Rect, factor: float) -> None:
    """Draw a numbered box for each `(number, element rectangle)` onto `img` (already scaled by
    `factor`; `rect` is the screen rectangle of the picture). The number sits inside the box's
    top-left corner, in white on the box's colour."""
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=14)  # the font built into Pillow: no file is read
    for number, r in marks:
        shown = intersect(r, rect)
        if shown is None:
            continue
        x0, y0 = (shown.left - rect.left) * factor, (shown.top - rect.top) * factor
        x1, y1 = (shown.right - rect.left) * factor, (shown.bottom - rect.top) * factor
        colour = _MARK_COLOURS[number % len(_MARK_COLOURS)]
        draw.rectangle((x0, y0, x1 - 1, y1 - 1), outline=colour, width=2)
        label = str(number)
        left, top, right, bottom = draw.textbbox((0, 0), label, font=font)
        w, h = right - left + 4, bottom - top + 4
        lx = min(max(x0, 0), max(0, img.width - w))
        ly = min(max(y0, 0), max(0, img.height - h))
        draw.rectangle((lx, ly, lx + w, ly + h), fill=colour)
        draw.text((lx + 2 - left, ly + 2 - top), label, fill=(255, 255, 255), font=font)


def sample_marked_picture(number: int) -> Picture:
    """A made-up picture (no screen content) with one numbered box, for `ghost llm-check`."""
    img = Image.new("RGB", (480, 240), (255, 255, 255))
    area = Rect(left=0, top=0, right=480, bottom=240)
    draw_marks(img, [(number, Rect(left=140, top=70, right=340, bottom=170))], area, 1.0)
    return img


def parse_mark(answer: str, valid: Collection[int]) -> int | None:
    """The number the model named: a whole number that is in `valid`, or 0 ("none"). The answer
    must be that number and nothing else (white space around it is fine). Anything else returns
    None: "12.", "about 12", "12 or 13", reasoning text, a number that was not drawn, an empty
    answer. Ghost never guesses which number was meant."""
    text = answer.strip()
    if not _WHOLE_NUMBER.fullmatch(text):
        return None
    number = int(text)
    return number if number == 0 or number in valid else None
