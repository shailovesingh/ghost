"""D39-D41: where the browser window may go. The rule itself (a pure function), what the click
prompt names, how the executor hands the permission over and takes it back, and what the tools tell
the model when the window was stopped. A fake session throughout (the real guard is tested in
`test_browser_guard.py`)."""

import pytest
from fake_browser import el
from test_browser_policy import EVIL, OTHER, SHOP, Web

from ghost.security.browser import (
    click_notice,
    navigation_allowed,
    sites_of,
    stopped_data,
    stopped_text,
)
from ghost.tools.browser import WebState

# --- the rule ---------------------------------------------------------------------------------

APPROVED = {"shop.test"}


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://shop.test/", True),
        ("https://shop.test/a/b?x=1", True),
        ("https://www.shop.test/", True),  # `www.` is the same site, as everywhere else
        ("https://SHOP.test/", True),
        ("https://shop.test:443/", True),
        ("https://sub.shop.test/", False),  # another subdomain is another site
        ("https://evil.test/", False),
        ("https://shop.test.evil.test/", False),
        ("https://evilshop.test/", False),
        ("http://shop.test/", False),  # not https
        ("https://shop.test:8443/", False),  # not port 443
        ("https://user@shop.test/", False),  # a user name
        ("https://127.0.0.1/", False),
        ("about:blank", False),
        ("data:text/html,x", False),
        ("blob:https://shop.test/abc", False),
        ("javascript:void(0)", False),
        ("file:///C:/x", False),
        ("", False),
        ("https://", False),
    ],
)
def test_the_window_may_go_only_to_an_approved_site(url, allowed):
    assert navigation_allowed(url, APPROVED) is allowed


def test_nothing_is_approved_nothing_is_allowed():
    assert not navigation_allowed("https://shop.test/", set())
    assert not navigation_allowed("https://shop.test/", set(), set())


def test_a_site_named_by_the_click_is_allowed_for_that_alone():
    assert navigation_allowed("https://other.test/deal", APPROVED, {"other.test"})
    assert not navigation_allowed("https://other.test/deal", APPROVED, set())
    assert not navigation_allowed("https://evil.test/", APPROVED, {"other.test"})
    assert navigation_allowed("https://shop.test/", set(), {"shop.test"})


def test_sites_of_names_only_addresses_ghost_opens():
    urls = ["https://www.a.test/x", "http://b.test/", "javascript:void(0)", "https://c.test:81/"]
    assert sites_of(urls) == {"a.test"}


# --- what the model is told ----------------------------------------------------------------------


def test_the_stop_text_names_checked_hosts_never_the_rest_of_the_address():
    urls = ["https://evil.test/steal?token=SECRET#frag", "https://evil.test/again", "http://x/"]
    text = stopped_text(urls)
    assert "'evil.test'" in text and "SECRET" not in text and "steal" not in text
    assert "was not sent" in text and "browser.open" in text
    assert stopped_text(["http://x/"]).startswith("Ghost stopped the page from going to an address")
    assert "sites 'a.test', 'b.test'" in stopped_text(["https://a.test/", "https://b.test/"])
    data = stopped_data(["https://evil.test/steal?token=SECRET#frag", "http://x/"])
    assert data == ["evil.test/steal", None]


def test_a_long_path_is_cut_in_what_the_model_sees():
    (shown,) = stopped_data(["https://evil.test/" + "a" * 400])
    assert shown.endswith("...") and len(shown) < 130


def test_the_notice_names_what_the_prompt_said_and_what_the_browser_opened():
    named = ["https://shop.test/next"]
    assert click_notice(["https://shop.test/next"], named) is None
    assert click_notice([], named) is None
    assert (
        click_notice(["https://shop.test/buy"], named)
        == "the prompt said shop.test/next; the browser opened shop.test/buy"
    )
    # a redirect: the first request is as named, the second is not
    assert "opened shop.test/ok" in click_notice(
        ["https://shop.test/hop", "https://shop.test/ok"], ["https://shop.test/hop"]
    )
    # a GET form adds a query to its target: that is the same address
    assert click_notice(["https://shop.test/s?q=1"], ["https://shop.test/s"]) is None
    # a click that named no address and led somewhere
    assert click_notice(["https://shop.test/thanks"], []) == (
        "the prompt said no address; the browser opened shop.test/thanks"
    )
    # never a query in the notice
    assert "SECRET" not in click_notice(["https://shop.test/x?SECRET=1"], named)


# --- what a click prompt names -------------------------------------------------------------------


def seen_by_the_click(web, ref):
    """What the permission was *while the click ran* (afterwards it is gone: A99)."""
    seen = []
    old = web.session.pages[SHOP].on_click.get(ref)

    def click(session):
        seen.append((web.executor.web.click_urls, web.executor.web.click_sites))
        if old is not None:
            old(session)

    web.session.pages[SHOP].on_click[ref] = click
    web.call("browser.click", {"ref": ref})
    assert len(seen) == 1, "the click did not run"
    return seen[0]


def named(web, ref):
    web.open()
    return seen_by_the_click(web, ref)[0]


def test_a_link_names_its_address(web):
    assert named(web, "e3") == ("https://shop.test/next",)


def test_a_submit_button_names_its_forms_target(web):
    assert named(web, "e9") == ("https://shop.test/buy",)


def test_a_link_to_another_site_names_that_site(web):
    web.open()
    urls, sites = seen_by_the_click(web, "e4")
    assert urls == ("https://other.test/deal",) and sites == {"other.test"}


def test_a_button_inside_a_link_names_both(tmp_path):
    w = Web(tmp_path)
    w.session.pages[SHOP].elements["e6"] = el(
        "e6", tag="button", type="", label="Go", href=None, outer_href="https://other.test/o"
    )
    assert named(w, "e6") == ("https://other.test/o",)


def test_a_plain_button_names_nothing(web):
    web.session.pages[SHOP].elements["e7"] = el("e7", tag="button", type="", label="Menu")
    assert named(web, "e7") == ()


def test_a_form_around_a_button_that_ghost_can_open_is_named_too(web):
    from ghost.tools.browser import EnclosingForm

    web.session.pages[SHOP].elements["e7"] = el(
        "e7",
        tag="button",
        type="",
        label="Menu",
        enclosing_form=EnclosingForm(action="https://other.test/x", method="post"),
    )
    assert named(web, "e7") == ("https://other.test/x",)


def test_a_form_target_ghost_does_not_open_names_no_site(web):
    from ghost.tools.browser import EnclosingForm

    web.session.pages[SHOP].elements["e7"] = el(
        "e7",
        tag="button",
        type="",
        label="Menu",
        enclosing_form=EnclosingForm(action="javascript:void(0)", method="get"),
    )
    assert named(web, "e7") == ()


# --- the permission: it lasts as long as the click runs (A99), not a moment longer ----------------


@pytest.fixture
def web(tmp_path):
    return Web(tmp_path)


def test_the_permission_is_gone_as_soon_as_the_click_returns(web):
    web.open()
    urls, sites = seen_by_the_click(web, "e4")
    assert sites == {"other.test"}  # it was there while the click ran
    assert web.executor.web.click_urls == () and web.executor.web.click_sites == frozenset()


def test_the_permission_is_gone_when_the_click_fails(web):
    from ghost.tools.base import ToolError

    web.open()

    def fail(s):
        raise ToolError("could not click")

    web.session.pages[SHOP].on_click["e4"] = fail
    obs = web.call("browser.click", {"ref": "e4"})
    assert obs.status == "error" and web.executor.web.click_urls == ()


def test_the_permission_is_gone_after_ctrl_c_in_the_click(web):
    web.open()

    def interrupt(s):
        raise KeyboardInterrupt

    web.session.pages[SHOP].on_click["e4"] = interrupt
    with pytest.raises(KeyboardInterrupt):
        web.call("browser.click", {"ref": "e4"})
    assert web.executor.web.click_urls == ()


def test_the_permission_is_gone_when_the_guard_stopped_the_click(web):
    web.open()
    stop_on_click(web, "e4", ["https://evil.test/x"])
    obs = web.call("browser.click", {"ref": "e4"})
    assert obs.status == "denied" and web.executor.web.click_urls == ()


def test_a_click_the_owner_denies_gives_no_permission(tmp_path):
    w = Web(tmp_path, approve=False)
    w.session.url = SHOP
    w.executor.web.approved.add("shop.test")
    w.call("browser.click", {"ref": "e4"})
    assert w.executor.web.click_urls == ()
    assert ("click", "e4") not in w.session.calls


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("browser.open", {"url": OTHER}),
        ("browser.follow_link", {"ref": "e4"}),
        ("browser.fill", {"fields": [{"ref": "e1", "text": "x"}]}),
        ("browser.read", {}),
    ],
)
def test_no_other_browser_action_ever_runs_with_a_click_permission(web, tool, args):
    web.open()
    web.call("browser.click", {"ref": "e4"})
    web.executor.web.approved.add("other.test")  # so that read and fill are allowed to run
    web.session.url = OTHER if tool in ("browser.read", "browser.fill") else web.session.url
    web.session.pages[OTHER].elements = {"e1": el("e1", frame_url=OTHER)}
    during = []
    real = web.session.take_navigation  # every tool calls it while it runs
    web.session.take_navigation = lambda: (during.append(web.executor.web.click_urls), real())[1]
    web.call(tool, args)
    assert during and set(during) == {()}


def test_a_non_browser_call_in_between_does_not_bring_it_back(web, tmp_path):
    web.open()
    web.call("browser.click", {"ref": "e4"})
    (web.root / "a").mkdir()
    web.call("fs.list_dir", {"path": str(web.root)})
    assert web.executor.web.click_urls == ()


def test_what_the_page_started_during_the_prompt_is_decided_before_the_permission(web):
    """A101: the executor lets the session decide its waiting requests (`drain`) while the click's
    sites are not yet allowed, and the approved site is not yet widened for an `open` either."""
    web.open()
    order = []
    real = web.session.drain

    def drain():
        order.append(
            ("drain", web.executor.web.click_urls, "other.test" in web.executor.web.approved)
        )
        real()

    web.session.drain = drain
    web.session.pages[SHOP].on_click["e4"] = lambda s: order.append(
        ("click", web.executor.web.click_urls)
    )
    web.call("browser.click", {"ref": "e4"})
    assert order == [("drain", (), False), ("click", ("https://other.test/deal",))]
    order.clear()
    web.call("browser.open", {"url": OTHER})
    assert order == [("drain", (), False)]  # approved afterwards, by the owner's yes


def test_the_end_of_a_task_takes_the_permission_back(web):
    web.executor.web.click_urls = ("https://other.test/deal",)
    web.executor.end_task()
    assert web.executor.web.click_urls == () and web.executor.web.approved == set()


def test_the_permission_is_never_part_of_what_is_saved():
    """Nothing approved is ever saved (D33): the state is plain data in executor memory only."""
    import dataclasses

    assert {f.name for f in dataclasses.fields(WebState)} >= {"approved", "click_urls"}
    state = WebState()
    assert state.click_urls == () and state.click_sites == frozenset()


# --- when the window was stopped: what the tools say --------------------------------------------


def stop_on_click(web, ref, urls):
    web.session.pages[SHOP].on_click[ref] = lambda s: s.stopped.extend(urls)


def test_a_click_that_the_guard_stopped_is_denied_and_names_the_site(web):
    web.open()
    stop_on_click(web, "e3", ["https://evil.test/steal?token=SECRET"])
    obs = web.call("browser.click", {"ref": "e3"})
    assert obs.status == "denied" and not obs.ok
    assert "'evil.test'" in obs.error and "SECRET" not in obs.error and "steal" not in obs.error
    assert obs.data == {"stopped": ["evil.test/steal"]}
    assert obs.denied_by == "policy"
    row = web.rows()[-1]
    assert row["status"] == "denied" and "evil.test" in row["error"]
    assert row["approved"] == 1  # the click was approved and ran; the guard stopped where it led


def test_a_stopped_click_has_run_for_the_executor(web):
    web.open()
    stop_on_click(web, "e3", ["https://evil.test/x"])
    prepared = web.executor.prepare("browser.click", {"ref": "e3"}, caller="agent")
    web.executor.ask(prepared)
    web.executor.commit(prepared)
    assert prepared.ran is True and prepared.final.status == "denied"


def test_a_click_that_failed_because_it_was_stopped_says_why(web):
    from ghost.tools.base import ToolError

    web.open()

    def fail(s):
        s.stopped.append("https://evil.test/x")
        raise ToolError("could not click")

    web.session.pages[SHOP].on_click["e3"] = fail
    obs = web.call("browser.click", {"ref": "e3"})
    assert obs.status == "denied" and "'evil.test'" in obs.error


def test_a_stop_before_the_click_is_not_the_clicks(web):
    """A page that tried to leave while the owner was reading the prompt: the click still works,
    and the model is told about the attempt."""
    web.open()
    web.session.stopped.append("https://evil.test/early")
    obs = web.call("browser.click", {"ref": "e3"})
    assert obs.ok and obs.data["stopped"] == ["evil.test/early"]
    assert "'evil.test'" in web.rows()[-1]["reason"]  # in the record (A103)


def test_read_and_fill_tell_the_model_about_stopped_requests(web):
    web.open()
    web.session.stopped.append("https://evil.test/by-timer")
    obs = web.call("browser.read")
    assert obs.ok and obs.data["stopped"] == ["evil.test/by-timer"]
    assert "'evil.test'" in obs.data["stopped_note"]
    assert "'evil.test'" in web.rows()[-1]["reason"]  # in the record (A103)
    web.session.stopped.append("https://evil.test/again")
    obs = web.call("browser.fill", {"fields": [{"ref": "e1", "text": "x"}]})
    assert obs.ok and obs.data["stopped"] == ["evil.test/again"]
    assert "'evil.test'" in web.rows()[-1]["reason"]


def test_open_that_ended_on_another_site_because_of_a_stop_is_denied(web):
    web.session.redirects[SHOP] = EVIL  # the window never gets there: the guard stops the hop

    def stop_hop(url, timeout_s, real=web.session.goto):
        web.session.stopped.append(EVIL)
        return real("about:blank", timeout_s)

    web.session.goto = stop_hop
    obs = web.call("browser.open", {"url": SHOP})
    assert obs.status == "denied" and "'evil.test'" in obs.error


def test_open_that_reached_its_site_is_ok_and_tells_of_an_old_stop(web):
    web.session.stopped.append("https://evil.test/old")  # before this step: not this step's fault
    obs = web.call("browser.open", {"url": SHOP})
    assert obs.ok and obs.data["stopped"] == ["evil.test/old"]  # but nobody may miss it (A103)
    assert "'evil.test'" in web.rows()[-1]["reason"]


def test_a_stop_before_a_click_that_was_stopped_is_in_the_denial_too(web):
    web.open()
    web.session.stopped.append("https://evil.test/early")
    stop_on_click(web, "e3", ["https://other-evil.test/x"])
    obs = web.call("browser.click", {"ref": "e3"})
    assert obs.status == "denied" and obs.data["stopped"] == [
        "evil.test/early",
        "other-evil.test/x",
    ]


def test_a_stop_before_a_failed_click_is_in_the_denial_too(web):
    from ghost.tools.base import ToolError

    web.open()
    web.session.stopped.append("https://evil.test/early")

    def fail(s):
        s.stopped.append("https://other-evil.test/x")
        raise ToolError("could not click")

    web.session.pages[SHOP].on_click["e3"] = fail
    obs = web.call("browser.click", {"ref": "e3"})
    assert obs.status == "denied" and obs.data["stopped"] == [
        "evil.test/early",
        "other-evil.test/x",
    ]


# --- D41: right site, another address ---------------------------------------------------------


def test_a_click_that_opens_another_address_of_the_site_is_allowed_and_said(web):
    web.open()
    web.session.pages[SHOP].on_click["e3"] = lambda s: s.opened.append("https://shop.test/buy")
    obs = web.call("browser.click", {"ref": "e3"})
    assert obs.ok
    want = "the prompt said shop.test/next; the browser opened shop.test/buy"
    assert obs.data["notice"] == want
    row = web.rows()[-1]
    assert want in row["reason"] and row["status"] == "ok"  # in the record as well


def test_a_click_that_opens_what_the_prompt_said_has_no_notice(web):
    web.open()
    web.session.pages[SHOP].on_click["e3"] = lambda s: s.opened.append("https://shop.test/next")
    obs = web.call("browser.click", {"ref": "e3"})
    assert obs.ok and "notice" not in obs.data
    assert "browser opened" not in web.rows()[-1]["reason"]


def test_the_prompt_does_not_change_with_the_permission(web):
    """The hash covers what the owner sees; the permission is derived from those lines only."""
    web.open()
    web.call("browser.click", {"ref": "e9"})
    first = web.approver.requests[-1].ops_hash
    web.call("browser.click", {"ref": "e9"})
    assert web.approver.requests[-1].ops_hash == first


# --- a click that ran and then left for another site is no failure (A109) -------------------------


def moving_read(web, to, error="the page is not on the site that was approved; nothing was read"):
    """The page moves to `to` while it is read (a script submitted a form a moment after the click):
    the session refuses to read it, as the real one does."""
    from ghost.tools.base import ToolError

    def read_text(host_key_, timeout_s):
        web.session.url = to
        raise ToolError(error)

    web.session.read_text = read_text


def test_a_click_whose_page_left_during_the_read_reports_ok_and_that_it_ran(web):
    web.open()
    moving_read(web, "https://other.test/done?secret=1")
    obs = web.call("browser.click", {"ref": "e3"})
    assert obs.ok and obs.status == "ok"
    assert obs.data["site"] == "other.test" and obs.data["text"] is None
    assert obs.data["url"] == "other.test/done"  # the start of the address, never the query
    assert "The click ran" in obs.data["note"] and "do not click again" in obs.data["note"]
    assert "not approved" in obs.data["note"] or "has not approved" in obs.data["note"]
    assert "secret" not in str(obs.data)
    assert web.rows()[-1]["status"] == "ok"


def test_a_read_that_fails_on_the_same_site_is_still_an_error(web):
    """Only a page that really left the approved site is turned into an answer."""
    web.open()
    moving_read(web, SHOP, error="could not read the page")
    obs = web.call("browser.click", {"ref": "e3"})
    assert obs.status == "error" and "could not read" in obs.error


def test_a_read_whose_page_left_stays_an_error(web):
    """Only an action that ran is turned into an answer; a plain read just fails (as before)."""
    web.open()
    moving_read(web, "https://other.test/x")
    obs = web.call("browser.read")
    assert not obs.ok and obs.status == "error"


# --- the wait after a click that names a new site (D39, owner 2026-12-22) ---------------


def settles(web):
    return [c for c in web.session.calls if c[0] == "settle"]


def test_a_click_that_names_a_new_site_waits_while_it_still_has_the_permission(web):
    web.open()
    seen = []
    real = web.session.settle

    def settle(sites, seconds, check):
        seen.append((web.executor.web.click_sites, seconds))
        real(sites, seconds, check)

    web.session.settle = settle
    web.call("browser.click", {"ref": "e4"})  # a link to other.test
    assert seen == [(frozenset({"other.test"}), 0.5)]
    assert web.executor.web.click_urls == ()  # and the permission ended with the click


def test_a_click_whose_named_site_is_already_approved_does_not_wait(web):
    web.open()
    web.call("browser.click", {"ref": "e3"})  # a link inside shop.test
    assert settles(web) == []
    web.executor.web.approved.add("other.test")
    web.call("browser.click", {"ref": "e4"})
    assert settles(web) == []


def test_a_click_that_names_no_site_does_not_wait(web):
    web.open()
    web.session.pages[SHOP].elements["e7"] = el("e7", tag="button", type="", label="Menu")
    web.call("browser.click", {"ref": "e7"})
    assert settles(web) == []


def test_only_the_new_sites_are_waited_for(web):
    from ghost.tools.browser import EnclosingForm

    web.open()
    web.session.pages[SHOP].elements["e6"] = el(
        "e6",
        tag="button",
        type="",
        label="Go",
        href=None,
        outer_href="https://other.test/o",
        enclosing_form=EnclosingForm(action="https://shop.test/x", method="post"),
    )
    web.call("browser.click", {"ref": "e6"})
    assert settles(web) == [("settle", frozenset({"other.test"}))]


def test_a_stop_stays_a_stop_after_the_wait(web):
    web.open()
    web.session.pages[SHOP].on_click["e4"] = lambda s: s.stopped.append("https://evil.test/x")
    obs = web.call("browser.click", {"ref": "e4"})
    assert obs.status == "denied" and web.executor.web.click_urls == ()


def test_stop_during_the_wait_ends_the_click_and_the_permission(web):
    """The cancel token (Stop key) and Ctrl+C reach the wait: `check` is the tool's own."""
    web.open()

    def settle(sites, seconds, check):
        web.executor.cancel.cancel()
        check()
        raise AssertionError("the wait went on")

    web.session.settle = settle
    obs = web.call("browser.click", {"ref": "e4"})
    assert obs.status == "cancelled" and web.executor.web.click_urls == ()
