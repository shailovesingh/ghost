"""A279 (`-m sandbox`, Windows): two boxes of one AppContainer profile cannot open each other,
whatever their capabilities are. Without the access rules `start_in_appcontainer` sets, a box can
read and write the other's memory (measured in `docs/plans/phase-9e-spike.md`)."""

import json
import sys

import pytest
from real_box import _real_box_fixture  # noqa: F401  (the fixture `real_box`)

from ghost import platform as ghost_platform
from ghost import sandbox

pytestmark = [
    pytest.mark.sandbox,
    pytest.mark.skipif(sys.platform != "win32", reason="the box is a Windows AppContainer"),
]


def _attack(tmp_path, real_box) -> list[str]:
    """What one box is given of another box of the same profile, and of its threads."""
    layout = real_box.layout(tmp_path / "data")
    victim = sandbox.start_box(layout, real_box.sid, "7a7a7a7a", "box_probe", "victim")
    try:
        ids = victim.stdout.readline().split()
        assert len(ids) == 3, victim.stderr.read()
        attacker = sandbox.start_box(
            layout, real_box.sid, "7b7b7b7b", "box_probe", "attack", *(i.decode() for i in ids)
        )
        try:
            line = attacker.stdout.readline()
            assert line, attacker.stderr.read()
        finally:
            attacker.close()
        assert victim.poll() is None  # it was there to be opened
        return json.loads(line)
    finally:
        victim.close()


def test_a_box_cannot_open_another_box_of_its_profile_or_its_threads(tmp_path, real_box):
    assert _attack(tmp_path, real_box) == []


def test_without_the_default_list_a_later_thread_can_be_opened(tmp_path, real_box, monkeypatch):
    monkeypatch.setattr(ghost_platform, "_set_default_access", lambda *args: None)
    given = _attack(tmp_path, real_box)
    assert "later thread: set_context" in given
    assert not [g for g in given if not g.startswith("later thread")]


def test_without_the_list_at_creation_the_process_can_be_opened(tmp_path, real_box, monkeypatch):
    """A301: the other half. No list for the process and first thread, as before the fix."""
    real = ghost_platform._access_list

    def none_at_creation(adv, k32, *more):
        return real(adv, k32, *more) if more else (None, None)

    monkeypatch.setattr(ghost_platform, "_access_list", none_at_creation)
    given = _attack(tmp_path, real_box)
    assert {"process: vm_read", "process: vm_write", "main thread: set_context"} <= set(given), (
        given
    )
