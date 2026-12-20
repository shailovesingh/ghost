"""The sweep of test_agent_kill_sweep.py with a slow disk: every save takes 0.2 s, so a step can
still be unsaved when the next one starts and the process dies (D34, review of round 1)."""

import pytest
from kill_case import check_sweep, sweep


@pytest.fixture(scope="module")
def swept(tmp_path_factory):
    return sweep(tmp_path_factory.mktemp("sweep_slow"), slow_save=0.2)


def test_with_slow_saves_nothing_is_repeated_and_nothing_runs_unasked(swept):
    check_sweep(swept)
