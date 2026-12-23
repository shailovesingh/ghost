"""Masking, scaling, marks and the strict answer parser of `tools/desktop/perception.py`.

No screen and no network: the pictures are small grids that the tests build themselves."""

from __future__ import annotations

import builtins
import io
import random
import re
from pathlib import Path

import pytest
from fake_desktop import make_element, make_entry, pixel
from PIL import Image

from ghost.tools.desktop import ElementInfo, Rect
from ghost.tools.desktop import perception as p

TARGET = 7
RECT = Rect(left=100, top=100, right=500, bottom=400)


def r(left: int, top: int, right: int, bottom: int) -> Rect:
    return Rect(left=left, top=top, right=right, bottom=bottom)


def entry(ref: str, pid: int, box: Rect):
    return make_entry(ref=ref, pid=pid, rect=box)


def area(rects) -> int:
    return sum(x.width * x.height for x in rects)


def kept_at(keep, x: int, y: int) -> int:
    """How many kept rectangles contain the pixel (must be 0 or 1: they never overlap)."""
    return sum(k.left <= x < k.right and k.top <= y < k.bottom for k in keep)


# --- keep_mask: a table of cases -----------------------------------------------------------


def test_the_target_alone_on_top_is_kept_whole():
    keep = p.keep_mask([entry("w:1", TARGET, RECT)], TARGET, RECT)
    assert area(keep) == RECT.width * RECT.height


def test_a_foreign_window_on_top_is_masked_where_it_covers_and_only_there():
    stack = [entry("w:2", 99, r(300, 0, 900, 900)), entry("w:1", TARGET, RECT)]
    keep = p.keep_mask(stack, TARGET, RECT)
    assert area(keep) == 200 * 300  # the left 200 columns of the window
    assert kept_at(keep, 299, 150) == 1 and kept_at(keep, 300, 150) == 0


def test_a_menu_of_the_same_process_is_kept_even_beyond_the_window():
    menu = entry("w:3", TARGET, r(150, 150, 700, 250))  # untitled pop-up, sticks out of the window
    stack = [menu, entry("w:1", TARGET, RECT)]
    keep = p.keep_mask(stack, TARGET, RECT)
    assert area(keep) == RECT.width * RECT.height
    assert all(k.right <= RECT.right and k.left >= RECT.left for k in keep)  # clipped to the window


def test_an_unknown_window_pid_0_on_top_is_masked():
    stack = [entry("w:2", 0, r(100, 100, 200, 200)), entry("w:1", TARGET, RECT)]
    keep = p.keep_mask(stack, TARGET, RECT)
    assert kept_at(keep, 150, 150) == 0 and kept_at(keep, 250, 150) == 1


def test_a_target_pid_of_0_keeps_nothing_even_if_windows_have_pid_0():
    stack = [entry("w:1", 0, RECT)]
    assert p.keep_mask(stack, 0, RECT) == []


def test_a_window_below_the_target_never_shows_through():
    stack = [entry("w:1", TARGET, RECT), entry("w:2", 99, r(0, 0, 2000, 2000))]
    assert area(p.keep_mask(stack, TARGET, RECT)) == RECT.width * RECT.height


def test_a_foreign_window_covering_everything_leaves_nothing():
    stack = [entry("w:2", 99, r(0, 0, 2000, 2000)), entry("w:1", TARGET, RECT)]
    assert p.keep_mask(stack, TARGET, RECT) == []


def test_a_part_that_no_window_covers_is_masked():
    # the target lists a rectangle smaller than the picture's: what nothing draws stays black
    keep = p.keep_mask([entry("w:1", TARGET, r(100, 100, 300, 400))], TARGET, RECT)
    assert area(keep) == 200 * 300 and kept_at(keep, 400, 200) == 0


def test_two_windows_of_the_target_with_a_foreign_one_between_them():
    top = entry("w:4", TARGET, r(100, 100, 200, 400))  # the target's own pop-up, topmost
    foreign = entry("w:3", 99, r(150, 100, 350, 400))
    bottom = entry("w:1", TARGET, RECT)
    keep = p.keep_mask([top, foreign, bottom], TARGET, RECT)
    assert kept_at(keep, 120, 200) == 1  # the pop-up, over the foreign window
    assert kept_at(keep, 250, 200) == 0  # the foreign window, over the target
    assert kept_at(keep, 400, 200) == 1  # the target itself


def test_keep_mask_agrees_with_a_pixel_by_pixel_reference_on_random_stacks():
    rng = random.Random(1234)
    for _ in range(300):
        area_ = r(rng.randint(0, 10), rng.randint(0, 10), rng.randint(20, 40), rng.randint(15, 30))
        stack = []
        for i in range(rng.randint(1, 7)):
            x, y = rng.randint(-5, 40), rng.randint(-5, 30)
            stack.append(
                entry(f"w:{i}", rng.choice([0, 1, 2, 3]), r(x, y, x + rng.randint(1, 30), y + 20))
            )
        target = rng.choice([0, 1, 2, 3])
        keep = p.keep_mask(stack, target, area_)
        for x in range(area_.left, area_.right):
            for y in range(area_.top, area_.bottom):
                top = next(
                    (
                        w
                        for w in stack
                        if w.rect.left <= x < w.rect.right and w.rect.top <= y < w.rect.bottom
                    ),
                    None,
                )
                expected = int(top is not None and target != 0 and top.pid == target)
                assert kept_at(keep, x, y) == expected, (x, y, stack, target)


# --- apply_mask on a small grid ------------------------------------------------------------


def raw_of(box: Rect) -> bytes:
    return bytes(
        c
        for y in range(box.top, box.bottom)
        for x in range(box.left, box.right)
        for c in pixel(x, y)
    )


def test_a_masked_pixel_is_exactly_black_and_a_kept_one_is_the_screens():
    box = r(10, 20, 16, 24)  # 6 x 4
    img = p.apply_mask(raw_of(box), box, box, [r(10, 20, 13, 24)], [])
    for x in range(10, 16):
        for y in range(20, 24):
            expected = pixel(x, y) if x < 13 else (0, 0, 0)
            assert img.getpixel((x - 10, y - 20)) == expected


def test_a_password_rectangle_is_black_inside_and_untouched_outside():
    box = r(0, 0, 6, 4)
    img = p.apply_mask(raw_of(box), box, box, [box], [r(2, 1, 4, 3)])
    for x in range(6):
        for y in range(4):
            inside = 2 <= x < 4 and 1 <= y < 3
            assert img.getpixel((x, y)) == ((0, 0, 0) if inside else pixel(x, y))


def test_the_part_of_the_window_that_is_off_the_screen_is_black():
    window = r(0, 0, 6, 4)
    on_screen = r(0, 0, 6, 2)  # the grab only covers the top half
    img = p.apply_mask(raw_of(on_screen), on_screen, window, [window], [])
    assert img.getpixel((3, 1)) == pixel(3, 1)
    assert img.getpixel((3, 2)) == (0, 0, 0) and img.getpixel((5, 3)) == (0, 0, 0)


def test_a_grab_of_the_wrong_size_is_an_error_not_a_garbled_picture():
    box = r(0, 0, 6, 4)
    with pytest.raises(ValueError):
        p.apply_mask(raw_of(box)[:-3], box, box, [box], [])


def test_nothing_kept_gives_an_all_black_picture():
    box = r(0, 0, 6, 4)
    img = p.apply_mask(raw_of(box), box, box, [], [])
    assert set(img.tobytes()) == {0}


# --- scale and encode ----------------------------------------------------------------------


def test_scale_shrinks_to_the_longest_side_and_never_enlarges():
    big, factor = p.scale(Image.new("RGB", (2560, 1440)))
    assert big.size == (1280, 720) and factor == 0.5
    tall, _ = p.scale(Image.new("RGB", (400, 3000)))
    assert tall.height == 1280 and tall.width == round(400 * 1280 / 3000)
    small, factor = p.scale(Image.new("RGB", (800, 600)))
    assert small.size == (800, 600) and factor == 1.0
    sliver, _ = p.scale(Image.new("RGB", (1, 5000)))
    assert sliver.size[0] >= 1


def test_the_png_decodes_to_the_same_pixels_and_a_huge_one_is_refused(monkeypatch):
    box = r(0, 0, 30, 20)
    img = p.apply_mask(raw_of(box), box, box, [box], [])
    data = p.encode_png(img)
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    back = Image.open(io.BytesIO(data))  # a test may open a file; Ghost's own code never does
    assert back.tobytes() == img.tobytes()
    monkeypatch.setattr(p, "MAX_PNG_BYTES", 50)
    with pytest.raises(p.PictureTooLarge):
        p.encode_png(img)


def test_password_rects_come_from_password_fields_with_an_area_only():
    nodes = [
        make_element(ref="e:1:1", is_password=True, rect=r(1, 1, 5, 5)),
        make_element(ref="e:1:2", is_password=False, rect=r(6, 6, 9, 9)),
        make_element(ref="e:1:3", is_password=True, rect=r(0, 0, 0, 0)),
    ]
    assert p.password_rects(nodes) == [r(1, 1, 5, 5)]


def test_an_edit_box_whose_password_flag_is_unknown_counts_as_a_password_other_types_do_not():
    nodes = [
        make_element(ref="e:1:1", control_type="Edit", password_unknown=True, rect=r(1, 1, 5, 5)),
        make_element(ref="e:1:2", control_type="Button", password_unknown=True, rect=r(6, 6, 9, 9)),
        make_element(ref="e:1:3", control_type="Edit", password_unknown=False, rect=r(2, 2, 4, 4)),
    ]
    assert p.password_rects(nodes) == [r(1, 1, 5, 5)]


# --- candidates ----------------------------------------------------------------------------

WIN = r(0, 0, 1000, 800)
ALL = [WIN]


def el(n: int, box: Rect | None = None, **kw) -> ElementInfo:
    base = {
        "ref": f"e:1:{n}",
        "rect": box or r(10 * n, 10, 10 * n + 40, 50),
        "name": f"el {n}",
        "depth": 1,
        "control_type": "Button",
    }
    return make_element(**(base | kw))


def pick(nodes, keep=ALL, blackout=(), readable=lambda e: True):
    return p.candidates(nodes, WIN, keep, list(blackout), readable)


def test_at_most_50_candidates_and_their_numbers_are_unique():
    chosen = pick([el(n) for n in range(1, 80)])
    assert len(chosen) == p.MAX_MARKS == 50
    assert len({e.ref for e in chosen}) == 50


def test_interactive_controls_come_first_and_keep_tree_order_inside_each_group():
    nodes = [
        el(1, control_type="Text", patterns=[]),
        el(2, control_type="Pane", patterns=["text"]),
        el(3, control_type="Button"),
        el(4, control_type="Custom", patterns=["invoke"]),  # no good type, but it can be invoked
        el(5, control_type="Edit"),
    ]
    assert [e.ref for e in pick(nodes)] == ["e:1:3", "e:1:4", "e:1:5", "e:1:1", "e:1:2"]


def test_a_non_interactive_element_cannot_push_out_an_interactive_one_at_the_cap():
    nodes = [el(n, control_type="Text", patterns=[]) for n in range(1, 60)] + [el(99)]
    assert pick(nodes)[0].ref == "e:1:99"


@pytest.mark.parametrize(
    "bad",
    [
        {"rect": r(10, 10, 17, 50)},  # 7 wide
        {"rect": r(10, 10, 50, 17)},  # 7 high
        {"rect": r(0, 0, 0, 0)},  # no area (invisible)
        {"rect": r(2000, 2000, 2100, 2100)},  # outside the window
        {"enabled": False},
        {"is_password": True},
        {"depth": 0},  # the window itself
        {"ref": ""},  # the stub of an owned window
        {"owned_window": "w:9"},
    ],
)
def test_elements_that_must_not_be_numbered_are_left_out(bad):
    nodes = [el(1), el(2, **bad)]
    assert [e.ref for e in pick(nodes)] == ["e:1:1"]


def test_an_element_just_big_enough_counts_and_a_clipped_one_counts_by_what_is_left():
    assert [e.ref for e in pick([el(1, r(10, 10, 18, 18))])] == ["e:1:1"]  # 8 x 8
    partly_out = el(2, r(990, 10, 1030, 50))  # only 10 pixels of it are in the window
    assert [e.ref for e in pick([partly_out])] == ["e:1:2"]
    barely_in = el(3, r(995, 10, 1030, 50))  # 5 pixels of it are in the window
    assert pick([barely_in]) == []


def test_masked_and_password_covered_elements_are_left_out():
    keep = [r(0, 0, 500, 800)]  # the right half is covered by another program
    nodes = [el(1, r(10, 10, 60, 60)), el(2, r(600, 10, 650, 60)), el(3, r(450, 10, 530, 60))]
    assert [e.ref for e in pick(nodes, keep)] == ["e:1:1", "e:1:3"]  # 3: 50 of 80 columns in
    secret = [r(0, 0, 100, 100)]
    assert pick([el(1, r(10, 10, 60, 60))], blackout=secret) == []


def test_an_element_the_read_rules_refuse_is_left_out():
    nodes = [el(1, process="notes"), el(2, process="secret")]
    assert [e.ref for e in pick(nodes, readable=lambda e: e.process_name != "secret")] == ["e:1:1"]


# --- draw_marks ----------------------------------------------------------------------------


def test_marks_are_drawn_at_the_scaled_position_and_only_inside_the_picture():
    img = Image.new("RGB", (200, 100), (255, 255, 255))
    area_ = r(1000, 500, 1400, 700)  # the window; the picture is it at half size
    p.draw_marks(
        img,
        [(1, r(1100, 550, 1200, 650)), (2, r(5000, 5000, 5100, 5100))],  # 2 is outside
        area_,
        0.5,
    )
    colour = p._MARK_COLOURS[1]
    assert img.getpixel((50, 25)) == colour  # the box's left edge, at (100, 50) * 0.5
    assert img.getpixel((75, 40)) == (255, 255, 255)  # inside the box, no label there
    assert img.getpixel((52, 27)) != (255, 255, 255)  # the label sits in the top-left corner
    assert img.getpixel((199, 99)) == (255, 255, 255)  # nothing was drawn for mark 2
    different = sum(
        1 for i in range(0, 200 * 100 * 3, 3) if img.tobytes()[i : i + 3] != b"\xff" * 3
    )
    assert 0 < different < 200 * 100 // 4


def test_a_mark_at_the_edge_of_the_picture_keeps_its_label_inside():
    img = Image.new("RGB", (100, 60), (255, 255, 255))
    area_ = r(0, 0, 100, 60)
    p.draw_marks(img, [(42, r(80, 40, 100, 60))], area_, 1.0)
    assert img.size == (100, 60)  # drawing never grows the picture or fails


def test_the_sample_picture_for_llm_check_has_one_numbered_box():
    img = p.sample_marked_picture(7)
    assert img.size == (480, 240)
    assert img.getpixel((140, 100)) == p._MARK_COLOURS[7 % len(p._MARK_COLOURS)]


# --- parse_mark: strict --------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer, expected",
    [("12", 12), (" 12 ", 12), ("12\n", 12), ("0", 0), ("1", 1), ("50", 50)],
)
def test_a_whole_number_from_the_table_or_zero_passes(answer, expected):
    assert p.parse_mark(answer, set(range(1, 51))) == expected


@pytest.mark.parametrize(
    "answer",
    [
        "12.",
        "about 12",
        "12 or 13",
        "12 13",
        "#12",
        "12:",
        "number 12",
        "",
        "   ",
        "51",  # not in the table
        "-1",
        "+12",
        "012",
        "00",
        "1.0",
        "1e1",
        "٣",  # an Arabic-Indic digit is not a digit here
        "１２",  # full-width digits
        "<think>the answer is 12</think>12",
        "The element is 12.",
        "12\n13",
        "99999",
        "NaN",
        "none",
    ],
)
def test_anything_else_is_no_clear_answer(answer):
    assert p.parse_mark(answer, set(range(1, 51))) is None


def test_a_number_that_was_not_drawn_is_refused_even_if_it_is_a_number():
    assert p.parse_mark("7", {1, 2, 3}) is None
    assert p.parse_mark("0", set()) == 0


# --- the Pillow rule (D45) -----------------------------------------------------------------

SRC = Path(__file__).parents[1] / "src" / "ghost"


def test_pillow_is_imported_only_by_perception_and_never_opens_a_file():
    importers, offenders = [], []
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if re.search(r"^\s*(from|import)\s+PIL\b", text, re.MULTILINE):
            importers.append(path.name)
        if re.search(r"\b(Image\.open|ImageFont\.truetype|ImageFont\.load\(|Image\.load)", text):
            offenders.append(path.name)
        if path.name != "perception.py" and re.search(r"\bPIL\b", text) and "Pillow" not in text:
            offenders.append(f"{path.name} mentions PIL")
    assert importers == ["perception.py"], importers
    assert offenders == [], offenders


def test_ghost_uses_only_the_pillow_modules_the_audit_ignore_depends_on():
    """The CI audit ignores GHSA-rr9w-vmjp-9cg9 (`ImageMath`, no fixed release as of Pillow 13.0.0)
    because Ghost never reaches it. This is that claim: perception imports exactly `Image`,
    `ImageDraw` and `ImageFont` from PIL, and nothing in `src` names `ImageMath` (A137)."""
    text = (SRC / "tools" / "desktop" / "perception.py").read_text(encoding="utf-8")
    assert re.findall(r"^from PIL import (.+)$", text, re.MULTILINE) == [
        "Image, ImageDraw, ImageFont"
    ]
    assert not [p.name for p in SRC.rglob("*.py") if "ImageMath" in p.read_text(encoding="utf-8")]


def test_building_a_picture_reads_no_file(monkeypatch):
    """The whole path (mask, scale, marks with the built-in font, encode) never opens a file."""

    def refuse(*a, **k):
        raise AssertionError("a file was opened")

    box = r(0, 0, 40, 30)
    raw = raw_of(box)
    monkeypatch.setattr(builtins, "open", refuse)
    img = p.apply_mask(raw, box, box, [box], [r(0, 0, 4, 4)])
    img, factor = p.scale(img)
    p.draw_marks(img, [(3, r(5, 5, 30, 20))], box, factor)
    assert p.encode_png(img)
