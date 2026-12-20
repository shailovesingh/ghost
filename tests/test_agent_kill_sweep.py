"""Kill tests, the sweep: die right after every saved step of a whole task, then resume in a new
process. Helpers are in kill_case.py; the same sweep with slow saves is in the _slow file."""

import pytest
from kill_case import check_sweep, sweep


@pytest.fixture(scope="module")
def swept(tmp_path_factory):
    return sweep(tmp_path_factory.mktemp("sweep"))


def test_killed_after_every_saved_step_nothing_is_repeated_and_nothing_runs_unasked(swept):
    check_sweep(swept)
