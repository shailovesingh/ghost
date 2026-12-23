"""One folder per task, one capability per box (Phase 8b, D59 as amended after A150; `-m sandbox`).

Task A's box must be able to use A's folder and nothing of task B's, nor of `data/tasks/` itself
(the host's index). The control is a box that holds A's capability on A's own folder: it can do
everything, which is what shows that a refusal is the grant's doing and not a broken probe.
Throwaway profile and folders under `tmp_path` only.
"""

import json
import sys

import pytest
from real_box import _real_box_fixture  # noqa: F401  (the fixture `real_box`)

from ghost import platform as ghost_platform
from ghost import sandbox
from ghost.agent.store import TaskStore

pytestmark = [
    pytest.mark.sandbox,
    pytest.mark.skipif(sys.platform != "win32", reason="the box is a Windows AppContainer"),
]

A, B = "aaaa0001", "bbbb0002"
TRIES = ("list", "read", "write_new_file", "overwrite", "make_subfolder", "delete")


def reach(layout, real_box, as_task, folder, name="tasks.db"):
    """What a box that holds `as_task`'s capability can do in `folder` (with the file `name`)."""
    process = sandbox.start_box(
        layout, real_box.sid, as_task, "box_probe", "reach", str(folder), name
    )
    try:
        return json.loads(process.stdout.readline())
    finally:
        process.close()


@pytest.fixture
def two_tasks(tmp_path, real_box):
    layout = real_box.layout(tmp_path / "data")
    store = TaskStore(tmp_path / "data")
    for task_id in (A, B):
        store.register(task_id, f"task {task_id}")
        (store.task_dir(task_id) / "tasks.db").write_bytes(f"PRIVATE state of {task_id}".encode())
        sandbox.make_task_dir(layout, task_id)  # the grant, which reaches the file the host made
    return layout, store


def test_a_box_uses_its_own_folder_fully(two_tasks, real_box):
    """The control."""
    layout, _ = two_tasks
    assert reach(layout, real_box, A, layout.task_dir(A)) == dict.fromkeys(TRIES, "ok")


@pytest.mark.parametrize("mine, theirs", [(A, B), (B, A)])
def test_a_box_cannot_list_read_write_or_delete_in_another_tasks_folder(
    two_tasks, real_box, mine, theirs
):
    layout, store = two_tasks
    got = reach(layout, real_box, mine, layout.task_dir(theirs))
    assert all(v.startswith("denied") for v in got.values()), got
    assert sorted(got) == sorted(TRIES)
    # and nothing of theirs changed
    assert store.db_path(theirs).read_bytes() == f"PRIVATE state of {theirs}".encode()
    assert sorted(p.name for p in store.task_dir(theirs).iterdir()) == ["tasks.db", "tmp"]


def test_a_box_cannot_use_the_host_only_folder_of_all_tasks(two_tasks, real_box):
    layout, store = two_tasks
    got = reach(layout, real_box, A, layout.tasks, store.path.name)  # data/tasks/: the index
    assert all(v.startswith("denied") for v in got.values()), got
    assert "FileNotFound" not in got["read"]  # refused, not "no such file"
    assert store.path.is_file() and not (layout.tasks / "from-the-box.txt").exists()


def test_the_boxs_own_profile_without_the_capability_reaches_no_task_folder(two_tasks, real_box):
    """The AppContainer SID alone (what round 1 granted) is not enough for any task's folder."""
    layout, _ = two_tasks
    process = ghost_platform.start_in_appcontainer(
        layout.python,
        ["-I", "-S", "-B", "-X", "utf8", str(layout.boot), "box_probe", "reach",
         str(layout.task_dir(A))],
        layout.runtime,
        sandbox.box_environment(layout, A),
        real_box.sid,
        [],  # no capability
    )  # fmt: skip
    try:
        got = json.loads(process.stdout.readline())
    finally:
        process.close()
    assert all(v.startswith("denied") for v in got.values()), got


def test_the_capability_is_made_from_the_task_id_and_differs_between_tasks():
    a1 = ghost_platform.derive_capability_sid(sandbox.capability_name(A))
    a2 = ghost_platform.derive_capability_sid(sandbox.capability_name(A))
    b = ghost_platform.derive_capability_sid(sandbox.capability_name(B))
    assert a1 == a2 != b and a1.startswith("S-1-15-3-")


def test_forgetting_a_task_removes_what_its_box_made(two_tasks, real_box):
    layout, store = two_tasks
    process = sandbox.start_box(
        layout, real_box.sid, A, "box_probe", "reach", str(layout.task_dir(A))
    )
    process.stdout.readline()
    process.close()
    (store.task_dir(A) / "tmp" / "kept-by-the-box.txt").write_text("a copy")
    (store.task_dir(A) / "stash").mkdir()
    (store.task_dir(A) / "stash" / "x.bin").write_bytes(b"x" * 5000)
    from ghost.agent.store import forget_tasks

    assert forget_tasks(store, [A]) == [A]
    assert not store.task_dir(A).exists() and store.task_dir(B).is_dir()


def test_a_grant_on_the_tasks_folder_left_by_round_1_is_taken_away_by_prepare(tmp_path, real_box):
    """A165: round 1 gave the profile SID Modify on `data/tasks/`, which every task folder made
    after it inherits. With it, box A reaches B's folder; `unshare_tasks_folder` (which `prepare`
    runs) takes it away from the folder and from the task folders that inherited it."""
    layout = real_box.layout(tmp_path / "data")
    layout.tasks.mkdir(parents=True)
    ghost_platform.grant_appcontainer(layout.tasks, real_box.sid, write=True)  # round 1's build
    store = TaskStore(tmp_path / "data")
    for task_id in (A, B):
        store.register(task_id, f"task {task_id}")
        (store.task_dir(task_id) / "tasks.db").write_bytes(f"PRIVATE state of {task_id}".encode())
        sandbox.make_task_dir(layout, task_id)
    got = reach(layout, real_box, A, layout.task_dir(B))
    assert got["read"] == "ok", got  # the hole this finding is about: it is real without the fix
    sandbox.unshare_tasks_folder(layout, real_box.sid)
    got = reach(layout, real_box, A, layout.task_dir(B))
    assert all(v.startswith("denied") for v in got.values()), got
    assert reach(layout, real_box, A, layout.task_dir(A)) == dict.fromkeys(TRIES, "ok")  # control
