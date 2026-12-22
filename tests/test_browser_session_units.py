"""The parts of `session.py` that need no browser: how the probe's answer is checked, how the page
text is cleaned, and the leak check. They run on text, with a stand-in for the session."""

import json
from types import SimpleNamespace

import pytest
from playwright.sync_api import Error as PlaywrightError

from ghost.tools.base import ToolError
from ghost.tools.browser.session import (
    PlaywrightSession,
    _element_info,
    _norm,
    _seq,
    _unescape,
    _unquote,
)

BASE = {
    "tag": "input", "type": "text", "role": "", "secret": False,
    "disabled": False, "readonly": False, "label": "Name", "href": None, "outer_href": None,
    "value": "Ann", "selected_text": None, "submit": False, "form": None,
    "contains_controls": False, "label_length": 4, "enclosing_form": None,
}  # fmt: skip


def info(**change):
    return _element_info(json.dumps(BASE | change), "e1", "https://shop.test/")


# --- the probe's answer is untrusted ------------------------------------------------------------


def test_a_good_answer_becomes_an_element():
    got = info()
    assert got.tag == "input" and got.frame_url == "https://shop.test/" and got.ref == "e1"


@pytest.mark.parametrize(
    "raw",
    [
        None,
        42,
        "not json",
        "[]",
        '"x"',
        json.dumps(BASE | {"extra": 1}),  # a key the model does not have
        json.dumps(BASE | {"secret": "yes"}),  # wrong type (strict)
        json.dumps(BASE | {"disabled": 1}),
        json.dumps(BASE | {"label": "x" * 201}),
        json.dumps(BASE | {"tag": 5}),
        json.dumps({k: v for k, v in BASE.items() if k != "tag"}),
        json.dumps(BASE | {"frame_url": "https://evil.test/"}),  # the page can't set it
        json.dumps(BASE | {"ref": "e99"}),
        "x" * 7_000_000,
    ],
)
def test_a_wrong_or_forged_answer_is_refused_with_a_fixed_message(raw):
    with pytest.raises(ToolError, match="something unexpected"):
        _element_info(raw, "e1", "https://shop.test/")


def test_the_old_closed_root_answer_is_no_answer_any_more():
    """The probe no longer reports closed roots (the browser is asked, in `_ask`): refused."""
    with pytest.raises(ToolError, match="something unexpected"):
        _element_info('{"closed": true}', "e1", "https://shop.test/")


def test_the_form_lists_are_checked_too():
    field = {
        "name": "q",
        "type": "text",
        "value": "v",
        "secret": False,
        "length": 1,
        "checked": None,
    }
    form = {"action": "https://a.test/", "method": "post", "more_fields": 0, "submitter": None}
    ok = info(form=form | {"fields": {"n": 1, "0": field}})
    assert ok.form.fields[0].name == "q"
    for bad in (
        {"n": 2, "0": field},  # a hole
        {"n": 1, "0": field, "extra": field},  # one too many
        {"n": True, "0": field},  # `True` is not a count
        {"n": 101, **{str(i): field for i in range(101)}},  # past the cap
        [field],  # an array, which the page's Array.prototype could have changed
        {"n": 1, "0": field | {"secret": "no"}},
        {"n": 1, "0": field | {"value": "x" * 50_001}},
    ):
        with pytest.raises(ToolError, match="something unexpected"):
            info(form=form | {"fields": bad})


def test_seq_accepts_only_an_exact_counted_object():
    assert _seq({"n": 0}, 5) == [] and _seq({"n": 2, "0": "a", "1": "b"}, 5) == ["a", "b"]
    for bad in (
        None,
        [],
        {},
        {"n": 1},
        {"n": -1},
        {"n": 6, **{str(i): 0 for i in range(6)}},
        {"n": 1.0, "0": 1},
    ):
        with pytest.raises(ValueError):
            _seq(bad, 5)


# --- the leak check -------------------------------------------------------------------------------

leaks = PlaywrightSession._leaks


def test_a_secret_of_four_or_more_characters_is_found_anywhere():
    assert leaks('- textbox "x": my hunter2 here', ["hunter2"])
    assert leaks("- text: 4111222233334444", ["4111222233334444"])
    assert leaks("abcd", ["abcd"])
    assert not leaks("- heading: Welcome", ["hunter2"])
    assert not leaks("anything", [])


def test_a_short_secret_is_found_only_as_a_value_or_a_text_line():
    """A secret of 1-3 characters would match every page: it is looked for in the two layouts a
    value has. This is the documented limit; the removal of nested lines is the main defence."""
    for text in ('- button "Odd" [ref=e5]: ab', "  - text: ab", "- textbox [ref=e2]: ab"):
        assert leaks(text, ["ab"]), text
    for text in (
        "- paragraph: abacus",
        '- heading "ab" [ref=e3]',
        "- text: about",
        "ab on its own",
    ):
        assert not leaks(text, ["ab"]), text


def test_the_leak_check_sees_a_value_through_yamls_quoting_and_escapes():
    """A43: the text writes a value in quotes, with escapes, once it looks like a number, holds a
    quote, a backslash, a colon or a control character; and white space can differ."""
    cases = [
        ('- textbox "CVC: 3 digits" [ref=e3]: "123"', "123"),  # short and quoted
        ('- \'textbox "PIN #" [ref=e3]\': "987"', "987"),
        ('- textbox [ref=e3]: "pa\\\\ss"', "pa\\ss"),  # a backslash is doubled
        ('- textbox [ref=e3]: "say \\"hi\\" now"', 'say "hi" now'),
        ("- button [ref=e3]: one two", "one  two"),  # two spaces became one
        ('- textbox [ref=e3]: "ab\\x07cd"', "ab\x07cd"),  # a control character
        ('- textbox [ref=e3]: "ab\\tcd\\nef"', "ab\tcd\nef"),
        ("- paragraph: x {braces} y", "{braces}"),
    ]
    for text, secret in cases:
        assert leaks(text, [secret]), (text, secret)
    assert not leaks('- textbox [ref=e3]: "other"', ["987"])
    assert leaks("- heading: hello\n- text: hunter2", ["hunter2"])  # the title is added as this


def test_invisible_characters_playwright_drops_or_changes_do_not_hide_a_value():
    """A60: Playwright drops a soft hyphen and a zero-width space from names and values and turns
    a byte-order mark into a space (checked in Chromium 160)."""
    for invisible in ("\u00ad", "\u200b", "\u200c", "\u200d", "\u2060", "\ufeff"):
        secret = f"pass{invisible}word1"
        assert leaks("- link [ref=e3]: password1", [secret]), repr(invisible)
        assert leaks("- link [ref=e3]: pass word1", [secret]), repr(invisible)
    assert not leaks("- link [ref=e3]: other", ["pass\u200bword1"])


def test_unquote_unescape_and_norm():
    assert _unquote("  - 'textbox \"a: b\" [ref=e2]': x") == '  - textbox "a: b" [ref=e2]: x'
    assert _unquote("- 'button \"it''s: ok\" [ref=e2]'") == '- button "it\'s: ok" [ref=e2]'
    assert _unquote("- 'iframe \"Pay: now\" [ref=f1e3]':") == '- iframe "Pay: now" [ref=f1e3]:'
    for plain in ('- textbox "a" [ref=e2]: x', "- text: 'quoted' value", "not a line"):
        assert _unquote(plain) == plain
    assert _unescape('a\\\\b \\"c\\" \\x07 \\n') == 'a\\b "c" \x07 \n'
    assert _norm(" a \"b\"\\ 'c' ") == "abc"


# --- page text: secrets and frames --------------------------------------------------------


def fake(secret_refs=(), frames_ok=()):
    """A stand-in for the session: which refs are secret and which iframe refs are allowed."""

    def element(ref, mode="self"):
        if ref == "boom":
            raise ToolError("gone")
        return SimpleNamespace(secret=ref in secret_refs)

    return SimpleNamespace(element=element, _frame_site_ok=lambda ref, key: ref in frames_ok)


def hide(text, **kw):
    return PlaywrightSession._hide_secrets(fake(**kw), text)


def test_the_value_and_every_line_under_a_secret_field_are_dropped():
    text = "\n".join(
        [
            '- textbox "Pw" [ref=e2]:',
            "  - /placeholder: Your password",
            "  - text: hunter2",
            '- textbox "Name" [ref=e3]:',
            "  - /placeholder: Your name",
            "  - text: Ann",
            '- textbox "Pw [ref=e9] x" [ref=e4]: sneaky1',
            "- paragraph: after",
        ]
    )
    out = hide(text, secret_refs={"e2", "e4"})
    assert out.split("\n") == [
        '- textbox "Pw" [ref=e2]: (value not shown)',
        '- textbox "Name" [ref=e3]:',
        "  - /placeholder: Your name",
        "  - text: Ann",
        '- textbox "Pw [ref=e9] x" [ref=e4]: (value not shown)',  # the ref after the name
        "- paragraph: after",
    ]


def test_a_label_with_a_colon_or_a_brace_does_not_hide_a_secret_field_from_the_filter():
    """A43: Playwright puts the whole key in quotes for such names; the line must still be read."""
    text = "\n".join(
        [
            '- \'textbox "CVC: 3 digits" [ref=e3]\': "123"',
            "- 'textbox \"Code {x}\" [ref=e4]':",
            "  - text: 987",
            "- 'textbox \"Name: first\" [ref=e5]': Ann",
        ]
    )
    out = hide(text, secret_refs={"e3", "e4"}).split("\n")
    assert out == [
        '- textbox "CVC: 3 digits" [ref=e3]: (value not shown)',
        '- textbox "Code {x}" [ref=e4]: (value not shown)',
        "- 'textbox \"Name: first\" [ref=e5]': Ann",  # an ordinary field is left as it was
    ]


def test_a_text_box_that_cannot_be_checked_is_hidden_and_so_is_every_one_past_the_limit():
    assert "(value not shown)" in hide('- textbox "A" [ref=boom]: v')
    assert "(value not shown)" in hide('- textbox "A": v')  # no reference at all
    many = "\n".join(f'- textbox "T{i}" [ref=e{i}]: v{i}' for i in range(60))
    out = hide(many).split("\n")
    assert out[49].endswith(": v49") and out[50].endswith("(value not shown)")


def drop(snapshot, key="shop.test", **kw):
    return PlaywrightSession._drop_foreign_frames(fake(**kw), snapshot, key)


PAGE = "\n".join(
    [
        "- generic [active] [ref=f1e1]:",
        '  - heading "Shop" [ref=f1e2]',
        "  - iframe [ref=f1e3]:",
        "    - /baseURI: https://ads.test/a",
        "    - paragraph [ref=f2e2]: ADVERT",
        "  - iframe [ref=f1e4]:",
        "    - paragraph [ref=f3e2]: inner same site",
        "  - paragraph [ref=f1e5]: after",
    ]
)


def test_foreign_frames_are_cut_out_and_accepted_ones_are_kept_even_when_refs_have_a_prefix():
    out = drop(PAGE, frames_ok={"f1e4"})
    assert "ADVERT" not in out and "baseURI" not in out
    assert "- iframe [ref=f1e3]: (content from another site, not shown)" in out
    assert "inner same site" in out and "after" in out


def test_a_frame_whose_title_has_a_colon_is_still_a_frame():
    """A43: `- 'iframe "Pay: now" [ref=f1e3]':` is quoted like any such key; if the filter did
    not read it, the advert's text (which has no reference of its own) would pass."""
    snapshot = "\n".join(
        [
            "- generic [ref=f1e1]:",
            "  - 'iframe \"Pay: now\" [ref=f1e3]':",
            "    - text: ADVERT",
            "  - 'iframe \"{ok}\" [ref=f1e4]':",
            "    - text: inner same site",
            "  - paragraph [ref=f1e5]: after",
        ]
    )
    out = drop(snapshot, frames_ok={"f1e4"})
    assert "ADVERT" not in out and "content from another site" in out
    assert "inner same site" in out and "after" in out
    with pytest.raises(ToolError, match="format Ghost does not understand"):
        drop(snapshot.replace("[ref=f1e3]", ""), frames_ok={"f1e4"})  # quoted, no reference


def test_a_frame_line_in_a_format_we_do_not_know_fails_closed():
    """A41/A51: if Playwright changes how it writes a frame, nothing is passed through."""
    for changed in (
        PAGE.replace("- iframe [ref=f1e3]:", "- frame [ref=f1e3]:"),  # renamed
        PAGE.replace("- iframe [ref=f1e3]:", "- iframe:"),  # no reference
        PAGE.replace("- iframe [ref=f1e3]:", "- iframe <f1e3>:"),  # another notation
    ):
        with pytest.raises(ToolError, match="format Ghost does not understand"):
            drop(changed, frames_ok={"f1e4"})


def test_a_reference_of_another_frame_outside_any_checked_frame_fails_closed():
    snapshot = "- generic [ref=e1]:\n  - paragraph [ref=e2]: mine\n  - paragraph [ref=f1e3]: theirs"
    with pytest.raises(ToolError, match="format Ghost does not understand"):
        drop(snapshot)
    assert "mine" in drop("- generic [ref=e1]:\n  - paragraph [ref=e2]: mine")


# --- the guard's decisions, on a fake protocol session (A100, A104) -----------------------------


class _FakeGuard:
    """Stands in for Ghost's protocol session: records what it is asked and can refuse."""

    def __init__(self, main_ids=("main",), refuse=None, dead=False):
        self.main_ids = list(main_ids)
        self.refuse = refuse
        self.dead = dead  # the session itself is gone: even a trivial question fails
        self.sent: list[tuple[str, dict]] = []
        self.handlers: dict = {}

    def on(self, event, handler):
        self.handlers[event] = handler

    def send(self, method, params=None):
        if self.dead:
            raise PlaywrightError("Target page, context or browser has been closed")
        if method == "Page.getFrameTree":
            self.sent.append((method, {}))
            return {"frameTree": {"frame": {"id": self.main_ids[0]}}}
        if self.refuse is not None:
            raise self.refuse
        self.sent.append((method, params))


class _Ctx:
    closed = False

    def close(self):
        self.closed = True


def _guarded(allow, guard, main_id="main"):
    s = object.__new__(PlaywrightSession)
    s._allow, s._guard, s._ctx = allow, guard, _Ctx()
    s._guard_failed = s._dead = False
    s._main_id, s._other_ids = main_id, set()
    s._stopped, s._opened = [], []
    return s


def _event(url="https://shop.test/x", frame="main", rid="r1"):
    return {"requestId": rid, "frameId": frame, "request": {"url": url}}


def _answers(guard):
    return [(m, p) for m, p in guard.sent if m != "Page.getFrameTree"]


def test_a_new_main_frame_id_is_looked_up_and_its_request_is_decided():
    """A104: the page's own frame can be replaced (a new id). A request from it is the window's."""
    guard = _FakeGuard(main_ids=["main2"])
    s = _guarded(lambda url: False, guard, main_id="main")
    s._on_request(_event(url="https://evil.test/x", frame="main2"))
    assert s._stopped == ["https://evil.test/x"]
    assert _answers(guard)[0][0] == "Fetch.fulfillRequest"  # stopped, not continued unchecked
    assert s._main_id == "main2"


def test_a_known_subframe_is_not_looked_up_again_and_is_not_judged():
    guard = _FakeGuard()
    s = _guarded(lambda url: False, guard)
    s._on_request(_event(frame="sub", rid="a"))
    s._on_request(_event(frame="sub", rid="b"))
    lookups = [m for m, _ in guard.sent if m == "Page.getFrameTree"]
    assert len(lookups) == 1 and s._stopped == []
    assert [m for m, _ in _answers(guard)] == ["Fetch.continueRequest"] * 2


@pytest.mark.parametrize("frame", [None, 7, {"a": 1}])
def test_an_unreadable_frame_id_counts_as_the_main_frame(frame):
    guard = _FakeGuard()
    s = _guarded(lambda url: False, guard)
    s._on_request(_event(url="https://evil.test/x", frame=frame))
    assert s._stopped == ["https://evil.test/x"]


def test_a_failed_lookup_of_the_main_frame_closes_the_browser():
    class Broken(_FakeGuard):
        def send(self, method, params=None):
            raise RuntimeError("no tree")

    s = _guarded(lambda url: True, Broken())
    s._on_request(_event(frame="new"))
    assert s._guard_failed and s._ctx.closed


@pytest.mark.parametrize("answer", ["allowed", "stopped"])
def test_a_held_request_that_is_gone_when_we_answer_does_not_close_the_browser(answer):
    """A100: Chromium refuses the answer ("Invalid InterceptionId") when the page cancelled the
    request while it was held. That is no leak and no broken guard."""
    guard = _FakeGuard(refuse=PlaywrightError("Invalid InterceptionId"))
    s = _guarded(lambda url: answer == "allowed", guard)
    s._on_request(_event())
    assert not s._guard_failed and not s._dead and not s._ctx.closed
    assert s._opened == []  # nothing counts as opened that was never answered


def test_an_answer_that_fails_in_another_way_still_closes_the_browser():
    guard = _FakeGuard(refuse=RuntimeError("something else"))
    s = _guarded(lambda url: True, guard)
    s._on_request(_event())
    assert s._guard_failed and s._ctx.closed


def test_a_rule_that_raises_still_closes_the_browser_and_answers_nothing_else():
    def explode(url):
        raise RuntimeError("the rule broke")

    guard = _FakeGuard()
    s = _guarded(explode, guard)
    s._on_request(_event())
    assert s._guard_failed and s._ctx.closed
    assert [m for m, _ in _answers(guard)] == ["Fetch.failRequest"]


# --- a guard whose own session is gone fails closed (A108) --------------------------------------


@pytest.mark.parametrize("answer", ["allowed", "stopped"])
def test_an_answer_that_fails_because_the_guard_is_gone_closes_the_browser(answer):
    """The request cannot be told from a gone guard by the error text: a trivial question can."""
    guard = _FakeGuard(dead=True)
    s = _guarded(lambda url: answer == "allowed", guard)
    s._on_request(_event())
    assert s._guard_failed and s._dead and s._ctx.closed


def test_a_gone_request_is_still_not_a_broken_guard():
    """A100 stays fixed: the answer fails but the guard answers the trivial question."""
    guard = _FakeGuard(refuse=PlaywrightError("Invalid InterceptionId"))
    s = _guarded(lambda url: True, guard)
    s._on_request(_event())
    assert not s._guard_failed and not s._ctx.closed


def test_a_drain_that_the_guard_cannot_answer_closes_the_browser():
    s = _guarded(lambda url: True, _FakeGuard(dead=True))
    s._closed = False
    s._page = SimpleNamespace(is_closed=lambda: False)
    s.drain()
    assert s._guard_failed and s._ctx.closed


def test_a_drain_that_works_leaves_the_browser_alone():
    guard = _FakeGuard()
    s = _guarded(lambda url: True, guard)
    s._closed = False
    s._page = SimpleNamespace(is_closed=lambda: False)
    s.drain()
    assert not s._guard_failed and [m for m, _ in guard.sent] == ["Page.getFrameTree"]


def test_the_end_of_the_guards_session_closes_the_browser():
    s = _guarded(lambda url: True, _FakeGuard())
    s._closed = False
    s._guard_closed()
    assert s._guard_failed and s._dead and s._ctx.closed


def test_the_guards_session_ending_while_ghost_closes_is_no_failure():
    s = _guarded(lambda url: True, _FakeGuard())
    s._closed = True  # `close()` is running: the session ends because we asked
    s._guard_closed()
    assert not s._guard_failed and not s._ctx.closed


def test_the_guard_listens_for_the_end_of_its_session():
    guard = _FakeGuard()
    s = _guarded(lambda url: True, guard)
    s._ctx = SimpleNamespace(new_cdp_session=lambda page: guard)
    s._page = object()
    s._start_guard()
    assert guard.handlers["close"] == s._guard_closed
    assert "Fetch.requestPaused" in guard.handlers
