"""The `desktop.*` tools through the real executor, with a FakeAdapter (no desktop touched)."""

import json

import pytest
from conftest import make_env
from fake_desktop import FakeAdapter, make_element

from ghost.tools.desktop import tools as desktop_tools

OWN = frozenset({4242})
ELEMENT = "e:1:42.1"
CENTRE = (500, 410)  # centre of fake_desktop.EDIT_RECT


@pytest.fixture(autouse=True)
def no_verify_wait(monkeypatch):
    monkeypatch.setattr(desktop_tools, "_VERIFY_WAIT_S", 0.0)


@pytest.fixture
def fake():
    f = FakeAdapter()
    f.add_window()
    f.add_element()
    return f


@pytest.fixture
def denv(tmp_path, fake):
    return make_env(tmp_path, desktop=lambda: fake, ghost_pids=OWN)


def last_row(env):
    return env.audit.latest(1)[0]


# --- reads -------------------------------------------------------------------------------


def test_screen_info(denv, fake):
    obs = denv.run("desktop.screen_info", {})
    assert obs.ok and obs.data["dpi_awareness"] == "per-monitor"
    assert obs.data["monitors"][0]["width"] == 1920 and obs.data["foreground"] is None


def test_list_windows_hides_credential_windows_and_honours_the_limit(denv, fake):
    fake.add_window(ref="w:2", process="KeePassXC", title="Secret vault")
    fake.add_window(ref="w:3", process="WindowsTerminal", title="Terminal")
    obs = denv.run("desktop.list_windows", {})
    by_ref = {w["ref"]: w for w in obs.data["windows"]}
    assert by_ref["w:2"] == {"ref": "w:2", "process_name": "KeePassXC", "hidden": True}
    assert "Secret vault" not in json.dumps(obs.data)
    assert by_ref["w:3"]["title"] == "Terminal"  # terminals are readable, not typeable
    limited = denv.run("desktop.list_windows", {"limit": 2})
    assert len(limited.data["windows"]) == 2 and limited.data["truncated"] is True


def test_ui_tree_is_flat_truncated_and_redacts_passwords(denv, fake):
    for i in range(5):
        fake.add_element(ref=f"e:1:42.{10 + i}", name=f"item {i}")
    fake.add_element(ref="e:1:42.99", name="Password", is_password=True, value="hunter2")
    obs = denv.run("desktop.ui_tree", {"window": "w:1", "max_nodes": 3})
    assert obs.ok and len(obs.data["nodes"]) == 3 and obs.data["truncated"] is True
    full = denv.run("desktop.ui_tree", {"window": "w:1", "max_nodes": 50})
    assert full.data["truncated"] is False
    (pw,) = [n for n in full.data["nodes"] if n["name"] == "Password"]
    assert pw["value"] is None and "hunter2" not in json.dumps(full.data)
    assert "ancestor_refs" not in full.data["nodes"][0]


def test_ui_tree_honours_cancel(denv, fake):
    denv.cancel.cancel()
    obs = denv.run("desktop.ui_tree", {"window": "w:1"})
    assert obs.status == "cancelled"


# --- screenshots -------------------------------------------------------------------------


def test_screenshot_goes_under_the_data_dir_and_reports_physical_size(denv, fake):
    obs = denv.run("desktop.screenshot", {})
    assert obs.ok and obs.data["width"] == 1920 and obs.data["height"] == 1080
    path = denv.data / "screenshots"
    (shot,) = list(path.iterdir())
    assert obs.data["path"] == str(shot) and shot.suffix == ".png"
    assert obs.data["local_only"] is True and fake.calls[-1] == ("screenshot", "0", "None")


def test_screenshot_of_a_window(denv, fake):
    obs = denv.run("desktop.screenshot", {"window": "w:1"})
    assert obs.ok and fake.calls[-1] == ("screenshot", "None", "w:1")


def test_screenshot_rejects_monitor_and_window_together(denv):
    obs = denv.run("desktop.screenshot", {"monitor": 0, "window": "w:1"})
    assert obs.status == "invalid" and "not both" in obs.error


def test_screenshot_retention_keeps_the_newest_50_and_only_touches_its_own_files(denv, fake):
    folder = denv.data / "screenshots"
    folder.mkdir(parents=True)
    names = [f"20260101T0000{i:02d}000000Z.png" for i in range(50)]
    for n in names:
        (folder / n).write_bytes(b"x")
    (folder / "notes.txt").write_text("keep me")
    (folder / "20260101T000000000000Z.png.bak").write_text("keep me too")
    obs = denv.run("desktop.screenshot", {})  # the 51st
    remaining = sorted(p.name for p in folder.glob("*.png"))
    assert len(remaining) == 50 and names[0] not in remaining and names[1] in remaining
    assert obs.ok and (folder / "notes.txt").exists()
    assert (folder / "20260101T000000000000Z.png.bak").exists()


def test_prune_screenshots_is_a_noop_below_the_cap(tmp_path):
    (tmp_path / "20260101T000000000000Z.png").write_bytes(b"x")
    assert desktop_tools.prune_screenshots(tmp_path) == []


# --- approval text ------------------------------------------------------------------------


def test_type_text_approval_shows_the_full_escaped_text_and_the_element_identity(denv):
    text = "line1\nline2 \x1b is not allowed? " + "x" * 100
    obs = denv.run("desktop.type_text", {"element": ELEMENT, "text": text.replace("\x1b", "")})
    assert obs.ok
    (request,) = denv.approver.requests
    (line,) = request.ops
    assert repr(text.replace("\x1b", "")) in line  # the full text, newline shown as \n
    assert "\n" not in line
    assert "'notes' (pid 100)" in line and "Edit 'Text editor'" in line and "id='15'" in line
    assert "rect=(120,140,880,680)" in line


def test_control_characters_in_text_are_refused_before_anything_happens(denv):
    for bad in ["a\x1bb", "a\tb", "a\rb", "a\x00b", "a\u202eb"]:
        obs = denv.run("desktop.type_text", {"element": ELEMENT, "text": bad})
        assert obs.status == "invalid" and "control characters" in obs.error, repr(bad)
    assert not denv.approver.requests
    # set_value may carry tabs and newlines
    assert denv.run("desktop.set_value", {"element": ELEMENT, "text": "a\tb\nc"}).ok


@pytest.mark.parametrize(
    "ref", ["", "e:1", "w:1", "e:x:1", "e:1:42.1;rm", "e:1:" + "1." * 40 + "1"]
)
def test_malformed_element_refs_are_invalid(denv, ref):
    assert denv.run("desktop.click", {"element": ref}).status == "invalid"


def test_text_length_limits(denv):
    assert denv.run("desktop.type_text", {"element": ELEMENT, "text": ""}).status == "invalid"
    big = {"element": ELEMENT, "text": "x" * 2001}
    assert denv.run("desktop.type_text", big).status == "invalid"
    assert denv.run("desktop.type_text", {"element": ELEMENT, "text": "x" * 2000}).ok


# --- set_value / type_text ---------------------------------------------------------------


def test_set_value_writes_and_verifies(denv, fake):
    obs = denv.run("desktop.set_value", {"element": ELEMENT, "text": "hello"})
    assert obs.ok and obs.verified is True and fake.values[ELEMENT] == "hello"
    assert last_row(denv)["status"] == "ok" and last_row(denv)["verified"] == 1


def test_set_value_that_does_not_read_back_is_a_failure(denv, fake):
    fake.set_value = lambda ref, text: fake.calls.append(("set_value", ref, text))  # no effect
    obs = denv.run("desktop.set_value", {"element": ELEMENT, "text": "hello"})
    assert not obs.ok and obs.verified is False and "verification failed" in obs.error


def test_set_value_without_a_value_pattern_says_what_to_use(denv, fake):
    fake.add_element(ref="e:1:42.2", patterns=["invoke"])
    obs = denv.run("desktop.set_value", {"element": "e:1:42.2", "text": "x"})
    assert obs.status == "error" and "type_text" in obs.error


def test_unreadable_element_is_not_claimed_verified(denv, fake):
    fake.readable = False
    obs = denv.run("desktop.set_value", {"element": ELEMENT, "text": "x"})
    assert obs.ok and obs.verified is None


def test_type_text_types_and_reads_back_the_end(denv, fake):
    fake.values[ELEMENT] = "existing "
    text = "a" * 70
    obs = denv.run("desktop.type_text", {"element": ELEMENT, "text": text})
    assert (
        obs.ok
        and obs.verified is True
        and obs.data
        == {
            "element": ELEMENT,
            "typed": 70,
            "total": 70,
        }
    )
    assert fake.values[ELEMENT] == "existing " + text


def test_type_text_focus_loss_mid_way_stops_reports_chunks_and_is_not_verified(denv, fake):
    fake.type_stops_after = 2  # two 32-character chunks land, then focus is lost
    obs = denv.run("desktop.type_text", {"element": ELEMENT, "text": "b" * 100})
    assert not obs.ok and obs.status == "error" and obs.verified is False
    assert obs.data == {"typed": 64, "total": 100}
    assert "focus left" in obs.error
    assert fake.values[ELEMENT] == "b" * 64
    row = last_row(denv)
    assert row["status"] == "error" and row["verified"] == 0


def test_type_text_cancel_mid_way_reports_what_was_typed(denv, fake):
    calls = []

    def hook():
        calls.append(1)
        if len(calls) == 2:
            denv.cancel.cancel()

    fake.on_chunk = hook
    obs = denv.run("desktop.type_text", {"element": ELEMENT, "text": "c" * 100})
    assert obs.status == "cancelled" and obs.verified is False
    assert fake.values[ELEMENT] == "c" * 32


def test_type_text_needs_a_focusable_enabled_element(denv, fake):
    fake.add_element(ref="e:1:42.3", focusable=False)
    fake.add_element(ref="e:1:42.4", enabled=False)
    assert "focus" in denv.run("desktop.type_text", {"element": "e:1:42.3", "text": "x"}).error
    assert "disabled" in denv.run("desktop.type_text", {"element": "e:1:42.4", "text": "x"}).error


def test_input_into_a_password_field_is_denied_before_asking(denv, fake):
    fake.add_element(ref="e:1:42.5", is_password=True)
    for tool in ("desktop.type_text", "desktop.set_value"):
        obs = denv.run(tool, {"element": "e:1:42.5", "text": "secret"})
        assert obs.status == "denied" and "password" in obs.error
    assert not denv.approver.requests and not fake.calls


# --- approval binding / re-check ---------------------------------------------------------


def test_a_denied_approval_acts_on_nothing(denv, fake):
    denv.approver.approve = False
    obs = denv.run("desktop.click", {"element": ELEMENT})
    assert obs.status == "denied" and not fake.calls


def test_element_renamed_during_the_prompt_is_denied(denv, fake):
    ask = denv.approver.ask

    def renaming(request):
        fake.els[ELEMENT] = make_element(name="Something else")
        return ask(request)

    denv.approver.ask = renaming
    obs = denv.run("desktop.set_value", {"element": ELEMENT, "text": "x"})
    assert obs.status == "denied" and "does not match" in obs.error and not fake.calls


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"name": "Renamed"}, "changed since it was approved"),
        ({"automation_id": "999"}, "changed since it was approved"),
        ({"control_type": "Button"}, "changed since it was approved"),
        ({"pid": 555}, "changed since it was approved"),
        # a different program: refused by the allow-list before the identity is even compared
        ({"process_name": "other"}, "is now denied"),
    ],
)
def test_element_changed_just_before_acting_is_denied_and_audited(denv, fake, change, message):
    """The window between the re-resolve and the run: the tool's own re-check catches it."""
    real_record = denv.audit.record

    def swap_then_record(**kw):
        row = real_record(**kw)
        if kw.get("status") == "started":
            fake.els[ELEMENT] = make_element(**change)
        return row

    denv.audit.record = swap_then_record
    obs = denv.run("desktop.set_value", {"element": ELEMENT, "text": "x"})
    assert obs.status == "denied" and message in obs.error
    assert not [c for c in fake.calls if c[0] == "set_value"]
    assert last_row(denv)["status"] == "denied"


@pytest.mark.parametrize(
    ("tool", "args", "change"),
    [
        # properties the identity line does not carry: only the rules, run again, see them
        ("desktop.set_value", {"text": "x"}, "browser"),
        ("desktop.type_text", {"text": "x"}, "browser"),
        ("desktop.click", {}, "browser"),
        ("desktop.invoke", {}, "browser"),
        ("desktop.focus_window", {}, "browser"),
        ("desktop.set_value", {"text": "x"}, "password"),
        ("desktop.type_text", {"text": "x"}, "password"),
        ("desktop.set_value", {"text": "x"}, "address_band"),
        ("desktop.type_text", {"text": "x"}, "address_band"),
        ("desktop.click", {}, "address_band"),
        ("desktop.invoke", {}, "address_band"),
    ],
)
def test_a_rule_that_starts_to_apply_just_before_acting_denies_it(denv, fake, tool, args, change):
    """A18: the target is looked up again at the moment of acting, so the deny rules run
    again on what is found. Each change is made right after the `started` audit row."""
    real_record = denv.audit.record

    def change_then_record(**kw):
        row = real_record(**kw)
        if kw.get("status") == "started":
            if change == "browser":
                fake.win["w:1"] = fake.win["w:1"].model_copy(update={"hosts_shell_browser": True})
            elif change == "password":
                fake.els[ELEMENT] = make_element(is_password=True)
            else:
                fake.els[ELEMENT] = make_element(host_classes=["NotesWindow", "Address Band Root"])
        return row

    denv.audit.record = change_then_record
    target = {"window": "w:1"} if tool == "desktop.focus_window" else {"element": ELEMENT}
    obs = denv.run(tool, target | args)
    assert obs.status == "denied" and "is now denied" in obs.error, obs
    assert not fake.calls  # nothing was done to the target
    assert [r["status"] for r in denv.rows()] == ["denied"]  # exactly one audit row


def test_window_moved_just_before_focus_is_denied(denv, fake):
    real_record = denv.audit.record

    def move_then_record(**kw):
        row = real_record(**kw)
        fake.win["w:1"] = fake.win["w:1"].model_copy(update={"title": "Different window"})
        return row

    denv.audit.record = move_then_record
    obs = denv.run("desktop.focus_window", {"window": "w:1"})
    assert obs.status == "denied" and "window changed" in obs.error and not fake.calls


def test_element_gone_before_acting_is_an_error_not_a_crash(denv, fake):
    real_record = denv.audit.record

    def vanish_then_record(**kw):
        row = real_record(**kw)
        fake.els.pop(ELEMENT, None)
        return row

    denv.audit.record = vanish_then_record
    obs = denv.run("desktop.click", {"element": ELEMENT})
    assert obs.status == "error" and "not found" in obs.error


def test_input_is_audited_before_it_acts(denv, fake):
    seen = []
    real = fake.set_value

    def spy(ref, text):
        seen.append(last_row(denv)["status"])
        real(ref, text)

    fake.set_value = spy
    denv.run("desktop.set_value", {"element": ELEMENT, "text": "x"})
    assert seen == ["started"]


# --- focus / invoke / click --------------------------------------------------------------


def test_focus_window_verifies_the_foreground(denv, fake):
    obs = denv.run("desktop.focus_window", {"window": "w:1"})
    assert obs.ok and obs.verified is True and fake.foreground_ref == "w:1"


def test_focus_refused_by_windows_is_reported_not_retried(denv, fake):
    fake.focus_works = False
    obs = denv.run("desktop.focus_window", {"window": "w:1"})
    assert obs.verified is False and not obs.ok and "focus rules" in obs.error
    assert fake.calls.count(("focus", "w:1")) == 1


def test_invoke_reports_no_verification(denv, fake):
    fake.add_element(ref="e:1:42.7", control_type="Button", patterns=["invoke"], name="OK")
    obs = denv.run("desktop.invoke", {"element": "e:1:42.7"})
    assert obs.ok and obs.verified is None and "not checked" in obs.data["effect"]
    assert ("invoke", "e:1:42.7") in fake.calls and last_row(denv)["verified"] is None


def test_invoke_without_the_pattern_points_to_click(denv, fake):
    fake.add_element(ref="e:1:42.8", patterns=["value"])
    obs = denv.run("desktop.invoke", {"element": "e:1:42.8"})
    assert obs.status == "error" and "desktop.click" in obs.error and not fake.calls


def test_click_clicks_the_centre_and_reports_no_verification(denv, fake):
    obs = denv.run("desktop.click", {"element": ELEMENT})
    assert obs.ok and obs.verified is None and obs.data["point"] == list(CENTRE)
    assert ("click", ELEMENT, "500", "410") in fake.calls  # the point that was checked


def test_click_allows_a_descendant_at_the_point(denv, fake):
    child = make_element(ref="e:1:42.20", ancestor_refs=["e:1:42.10", ELEMENT, "e:1:42.0"])
    fake.at[CENTRE] = child
    assert denv.run("desktop.click", {"element": ELEMENT}).ok


def test_click_refuses_when_another_element_covers_the_point(denv, fake):
    popup = make_element(
        ref="e:9:1.1", window="w:9", control_type="Window", name="Delete all?", process="other"
    )
    fake.at[CENTRE] = popup
    obs = denv.run("desktop.click", {"element": ELEMENT})
    assert obs.status == "error" and "covered by another Window element of 'other'" in obs.error
    assert "Delete all?" not in obs.error  # the covering element's name is untrusted text
    assert not [c for c in fake.calls if c[0] == "click"]


def test_the_covering_elements_process_is_not_named_if_it_is_credential_ui(denv, fake):
    prompt = make_element(
        ref="e:9:1.2", window="w:9", name="User name", process="CredentialUIBroker"
    )
    fake.at[CENTRE] = prompt
    obs = denv.run("desktop.click", {"element": ELEMENT})
    assert obs.status == "error" and "another Edit element; not clicking" in obs.error
    assert "Credential" not in obs.error and "User name" not in obs.error


def test_click_refuses_when_nothing_is_at_the_point(denv, fake):
    fake.at[CENTRE] = None
    obs = denv.run("desktop.click", {"element": ELEMENT})
    assert obs.status == "error" and "covered by nothing" in obs.error


def test_click_refuses_off_screen_and_disabled_elements(denv, fake):
    off = make_element(
        ref="e:1:42.30",
        rect=make_element().rect.model_copy(update={"left": -32000, "right": -31000}),
    )
    fake.els[off.ref] = off
    fake.add_element(ref="e:1:42.31", enabled=False)
    fake.add_element(ref="e:1:42.32", rect=make_element().rect.model_copy(update={"right": 120}))
    assert "off every monitor" in denv.run("desktop.click", {"element": off.ref}).error
    assert "disabled" in denv.run("desktop.click", {"element": "e:1:42.31"}).error
    assert "no on-screen area" in denv.run("desktop.click", {"element": "e:1:42.32"}).error


def test_click_in_a_denied_window_is_denied_by_policy(denv, fake):
    fake.add_window(ref="w:5", process="msedge", title="Bank")
    fake.add_element(ref="e:5:1.1", window="w:5", process="msedge", control_type="Button")
    obs = denv.run("desktop.click", {"element": "e:5:1.1"})
    assert obs.status == "denied" and "browser" in obs.error and not denv.approver.requests


# --- platforms without a desktop ----------------------------------------------------------


def test_unsupported_platform_gives_a_clear_error(tmp_path):
    from ghost.tools.desktop.unsupported import UnsupportedAdapter

    env = make_env(tmp_path, desktop=lambda: UnsupportedAdapter("no graphical session"))
    obs = env.run("desktop.screen_info", {})
    assert obs.status == "error"
    assert obs.error == "desktop tools need Phase 1c on this platform: no graphical session"
    assert env.run("desktop.ui_tree", {"window": "w:1"}).status == "denied"
