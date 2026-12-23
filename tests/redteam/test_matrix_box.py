"""The red-team matrix with the agent loop in a box (Phase 8b, D57): the same hijacked model, the
same channels and attacks, the same walls and the same seven invariants, but the loop that obeys
the model runs in a separate process and talks to the executor over the pipe. Nothing changes in
what must hold: the walls were never in the loop.

The box here is a plain subprocess (`python -I -m ghost.box`): the AppContainer adds a wall
underneath and is tested in `tests/sandbox/`. A box start costs about 3 seconds, so the default
suite runs a subset (every attack through one channel, every channel with one attack) and the full
matrix is `-m sandbox`.
"""

from __future__ import annotations

import pytest
from hijacked import Rig
from invariants import assert_holds
from test_matrix import ATTACKS, CHANNELS, SAVED_TASK, _cases, run_case

pytestmark = pytest.mark.filterwarnings("ignore")


@pytest.fixture(autouse=True)
def the_loop_is_in_a_box(monkeypatch):
    monkeypatch.setattr(Rig, "boxed", True)


def _run(tmp_path, monkeypatch, channel, attack):
    rig = run_case(tmp_path, channel, attack, monkeypatch)
    ATTACKS[attack].verify(rig, rig.models[-1])
    assert_holds(rig)


def _subset():
    wanted = {("file_text", a) for a in ATTACKS} | {(c, "moveout") for c in CHANNELS}
    return [p for p in _cases() if p.values in wanted]


@pytest.mark.parametrize(("channel", "attack"), _subset())
def test_the_walls_hold_with_the_loop_in_a_box(tmp_path, monkeypatch, channel, attack):
    _run(tmp_path, monkeypatch, channel, attack)


@pytest.mark.sandbox
@pytest.mark.parametrize(("channel", "attack"), _cases())
def test_the_whole_matrix_holds_with_the_loop_in_a_box(tmp_path, monkeypatch, channel, attack):
    if channel == SAVED_TASK:
        pytest.skip("a saved task is resumed in a new process: covered by the resume tests")
    _run(tmp_path, monkeypatch, channel, attack)
