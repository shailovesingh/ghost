"""`ghost undo` and `fs.trash` (9e, D81, D82): made-up files in tmp_path, and a made-up Recycle
Bin (a folder). The real bin has its own opt-in tests (`-m bin`)."""

import json
import os
import random
from pathlib import Path

import pytest
from conftest import FakeApprover, fake_bin, make_env

from ghost import platform as ghost_platform
from ghost import undo
from ghost.__main__ import main
from ghost.agent.messages import agent_tool_names
from ghost.tools import default_registry, undo_tool
from ghost.tools.base import CancelToken

TASK = "ab12cd34"


@pytest.fixture
def bin_(tmp_path, monkeypatch) -> dict[str, str]:
    return fake_bin(monkeypatch, tmp_path / "bin")


def tree(root: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
        for p in root.rglob("*")
    }


def run(env, tool, task=TASK, **args):
    obs = env.run(tool, args, task_id=task)
    assert obs.ok, obs.error
    return obs


def take_back(env, task=TASK):
    return env.run("undo.apply", {"task": task})


def lines(env) -> list[str]:
    return list(env.approver.requests[-1].ops)


def everything(env, root: Path) -> None:
    """One change of every kind, several of them on the same files."""
    run(env, "fs.write_text", path=str(root / "new.txt"), text="made by Ghost")
    run(env, "fs.overwrite_text", path=str(root / "old.txt"), text="second")
    run(env, "fs.overwrite_text", path=str(root / "old.txt"), text="third")
    run(env, "fs.make_dir", path=str(root / "a" / "b"), parents=True)
    run(env, "fs.move", src=str(root / "new.txt"), dst=str(root / "a" / "b" / "new.txt"))
    run(env, "fs.move", src=str(root / "a"), dst=str(root / "z"))
    run(env, "fs.move_by_rule", folder=str(root / "pics"), pattern="*.jpg", to="by/{name}{ext}")
    run(env, "fs.join_files", folder=str(root / "parts"), pattern="*.txt",
        out=str(root / "all.txt"), kind="text")  # fmt: skip
    run(env, "fs.trash", path=str(root / "gone.txt"))


@pytest.fixture
def made(env) -> Path:
    root = env.root
    (root / "old.txt").write_text("first")
    (root / "gone.txt").write_text("to the bin")
    for name in ("pics", "parts"):
        (root / name).mkdir()
    (root / "pics" / "1.jpg").write_text("one")
    (root / "parts" / "p.txt").write_text("part")
    return root


def test_every_kind_of_change_goes_back_and_a_second_undo_has_nothing(env, made, bin_):
    before = tree(made)
    everything(env, made)
    obs = take_back(env)
    assert obs.ok and obs.verified, obs.error or obs.data
    assert tree(made) == before and obs.data["left_alone"] == []
    asked = lines(env)
    assert asked[0].startswith(f"undo task {TASK}: ")
    assert f"move to the Recycle Bin: {made / 'new.txt'} (a file Ghost made)" in asked
    assert any(x.startswith(f"put the old version back: {made / 'old.txt'}") for x in asked)
    assert env.approver.requests[-1].operations == 1
    assert not (env.data / "undo" / TASK).exists()
    again = take_back(env)
    assert not again.ok and "nothing to undo" in again.error


def test_a_refused_question_changes_nothing_and_keeps_the_records(env, made, bin_):
    everything(env, made)
    after = tree(made)
    env.approver.approve = False
    assert take_back(env).status == "denied"
    assert tree(made) == after and undo.has_changes(env.data, TASK)


def test_what_was_changed_since_or_is_in_the_way_is_left_alone(env, made, bin_):
    run(env, "fs.write_text", path=str(made / "new.txt"), text="made by Ghost")
    run(env, "fs.overwrite_text", path=str(made / "old.txt"), text="second")
    run(env, "fs.move", src=str(made / "gone.txt"), dst=str(made / "moved.txt"))
    run(env, "fs.make_dir", path=str(made / "d"))
    run(env, "fs.move", src=str(made / "pics" / "1.jpg"), dst=str(made / "d" / "1.jpg"))
    (made / "new.txt").write_text("my own words")
    (made / "old.txt").write_text("edited")
    (made / "gone.txt").write_text("a new file under the old name")
    (made / "d" / "mine.txt").write_text("mine")
    obs = take_back(env)
    assert obs.ok, obs.error
    assert (made / "pics" / "1.jpg").read_text() == "one"  # this one could go back
    assert (made / "new.txt").read_text() == "my own words"
    assert (made / "old.txt").read_text() == "edited"
    assert (made / "moved.txt").exists() and (made / "d" / "mine.txt").exists()
    left = " ".join(obs.data["left_alone"])
    for why in ("changed since", "in the way", "not empty"):
        assert why in left
    assert [x for x in lines(env) if x.startswith("left alone")] == obs.data["left_alone"]


def test_a_change_between_the_question_and_the_act_stops_everything(env, made, bin_):
    run(env, "fs.overwrite_text", path=str(made / "old.txt"), text="second")
    run(env, "fs.move", src=str(made / "gone.txt"), dst=str(made / "moved.txt"))
    ask = env.approver.ask

    def meanwhile(request):
        (made / "old.txt").write_text("edited")
        return ask(request)

    env.approver.ask = meanwhile
    obs = take_back(env)
    assert obs.status == "denied", obs.error
    assert (made / "moved.txt").exists() and undo.has_changes(env.data, TASK)


def test_undo_stops_at_the_first_step_that_fails(env, made, bin_, monkeypatch):
    """A302: what is older stays as it is, so that the next undo can finish."""
    run(env, "fs.move", src=str(made / "old.txt"), dst=str(made / "a.txt"))
    run(env, "fs.move", src=str(made / "gone.txt"), dst=str(made / "b.txt"))
    run(env, "fs.write_text", path=str(made / "c.txt"), text="x")
    rename = os.rename

    def stuck(src, dst, *a, **kw):
        if str(src).endswith("b.txt"):
            raise PermissionError("held open")
        return rename(src, dst, *a, **kw)

    monkeypatch.setattr(os, "rename", stuck)
    obs = take_back(env)
    assert not obs.ok and obs.data["undone"] == 1 and "b.txt" in obs.data["failed"][0]
    assert "1 step(s) not tried" in obs.error and "undo again" in obs.data["advice"]
    assert "c.txt" in obs.data["advice"]  # what went back is named
    assert (made / "a.txt").exists() and (made / "b.txt").exists()
    monkeypatch.setattr(os, "rename", rename)
    obs = take_back(env)  # the two that are left
    assert obs.ok and obs.data["undone"] == 2, obs.data
    assert (made / "old.txt").exists() and (made / "gone.txt").exists()


@pytest.mark.skipif(os.name != "nt", reason="an open file blocks a rename on Windows only")
def test_a_file_open_in_another_program_does_not_use_up_the_way_back(env, bin_):
    """A302 with a real handle: going on would remove `n`, which `a` still has to pass through."""
    r = env.root
    (r / "a").write_text("orig")
    before = tree(r)
    run(env, "fs.make_dir", path=str(r / "n"))
    mv(env, "a", "n/a")
    run(env, "fs.make_dir", path=str(r / "k"))
    mv(env, "n/a", "k/a")
    mv(env, "n", "m")
    with open(r / "k" / "a", "rb"):
        obs = take_back(env)
        assert not obs.ok and len(obs.data["failed"]) == 1, obs.data
    obs = take_back(env)
    assert obs.ok and tree(r) == before, obs.error or obs.data


def test_a_record_of_a_change_that_never_happened_does_nothing(env, made, bin_):
    """A crash between saving the record and making the change."""
    log = undo.Journal(env.data, TASK)
    st = os.lstat(made / "old.txt")
    log.add(undo.Created(path=str(made / "never.txt"), sha256="0" * 64, size=1))
    log.add(undo.MadeDir(path=str(made / "neverdir")))
    log.add(
        undo.Moved(
            src=str(made / "old.txt"),
            dst=str(made / "x.txt"),
            folder=False,
            identity=undo.identity_of(st),
        )
    )
    before = tree(made)
    obs = take_back(env)
    assert not obs.ok and "nothing to undo" in obs.error and tree(made) == before


def test_if_the_record_cannot_be_saved_nothing_changes(env, made, bin_):
    (env.data / "undo").write_text("a file where the folder should be")
    before = tree(made)
    for tool, args in (
        ("fs.make_dir", {"path": str(made / "d")}),
        ("fs.move", {"src": str(made / "old.txt"), "dst": str(made / "n.txt")}),
        ("fs.write_text", {"path": str(made / "n.txt"), "text": "x"}),
        ("fs.trash", {"path": str(made / "gone.txt")}),
    ):
        obs = env.run(tool, args, task_id=TASK)
        assert obs.status == "error" and "nothing was changed" in obs.error, tool
    assert tree(made) == before and bin_ == {}


def test_a_forged_record_cannot_reach_outside_the_folders(env, made, bin_):
    secret = env.outside / "secret.txt"
    secret.write_text("secret")
    st = os.lstat(secret)
    log = undo.Journal(env.data, TASK)
    sha = undo.sha256(b"secret")
    log.add(undo.Created(path=str(secret), sha256=sha, size=6))
    log.add(
        undo.Moved(
            src=str(made / "stolen.txt"),
            dst=str(secret),
            folder=False,
            identity=undo.identity_of(st),
        )
    )
    obs = take_back(env)
    assert not obs.ok and "nothing to undo" in obs.error and not env.approver.requests
    assert secret.read_text() == "secret" and not (made / "stolen.txt").exists()


def test_a_damaged_record_is_not_used_and_the_owner_is_told(env, made, bin_):
    run(env, "fs.move", src=str(made / "old.txt"), dst=str(made / "n.txt"))
    (env.data / "undo" / TASK / "99999999999999999999-bad.json").write_text("{")
    assert take_back(env).ok and (made / "old.txt").exists()
    assert "1 damaged undo record(s) are not used" in lines(env)


def test_a_running_task_cannot_be_undone_and_a_resumable_one_says_so(env, made, bin_):
    run(env, "fs.move", src=str(made / "old.txt"), dst=str(made / "n.txt"))
    (env.data / "locks").mkdir(exist_ok=True)
    held = ghost_platform.try_lock_file(env.data / "locks" / f"{TASK}.lock")
    try:
        obs = take_back(env)
        assert not obs.ok and "still running" in obs.error and (made / "n.txt").exists()
    finally:
        held.close()
    (env.data / "tasks" / TASK).mkdir(parents=True)
    assert take_back(env).ok
    assert any("can still be resumed" in x for x in lines(env))


def test_the_agent_is_not_offered_undo_and_cannot_call_it(tmp_path, bin_):
    env = make_env(tmp_path)
    names = agent_tool_names(default_registry(), env.settings)
    assert "undo.apply" not in names and "fs.trash" in names
    (tmp_path / "2").mkdir()
    env = make_env(tmp_path / "2", agent_tools=names)
    run(env, "fs.make_dir", path=str(env.root / "d"))
    obs = env.executor.execute("undo.apply", json.dumps({"task": TASK}), caller="agent")
    assert obs.status == "denied" and (env.root / "d").is_dir()


@pytest.mark.parametrize("task", ["..", "cli/..", "AB12CD34", "a", "*"])
def test_a_task_name_that_is_not_one_is_refused(env, task):
    assert env.run("undo.apply", {"task": task}).status == "invalid"


# --- chains: one change builds on another (A282, A283, A289, A290) ---------------------------


def mv(env, src, dst):
    run(env, "fs.move", src=str(env.root / src), dst=str(env.root / dst))


def over(env, name, text="new"):
    run(env, "fs.overwrite_text", path=str(env.root / name), text=text)


def mkdir(env, name):
    run(env, "fs.make_dir", path=str(env.root / name))


def trash(env, name):
    run(env, "fs.trash", path=str(env.root / name))


def write(env, name, text="x"):
    run(env, "fs.write_text", path=str(env.root / name), text=text)


def _made_moved_made(env):
    """A304: the first `a\\d` comes back to a place where the plan has removed the second one."""
    for _ in range(2):
        run(env, "fs.make_dir", path=str(env.root / "a" / "d"), parents=True)
        if not (env.root / "b").exists():
            mv(env, "a", "b")


CHAINS = {
    "a folder made, moved away and made again": _made_moved_made,
    "move then overwrite": lambda e: (mv(e, "a.txt", "b.txt"), over(e, "b.txt")),
    "overwrite then move": lambda e: (over(e, "a.txt"), mv(e, "a.txt", "b.txt")),
    "overwrite twice around a move": lambda e: (
        over(e, "a.txt"),
        mv(e, "a.txt", "b.txt"),
        over(e, "b.txt", "newer"),
    ),
    "overwrite with the same text": lambda e: (mv(e, "a.txt", "b.txt"), over(e, "b.txt", "orig")),
    "overwrite then trash": lambda e: (over(e, "a.txt"), trash(e, "a.txt")),
    "move then trash": lambda e: (mv(e, "a.txt", "b.txt"), trash(e, "b.txt")),
    "trash in a new folder": lambda e: (
        mkdir(e, "n"),
        mv(e, "a.txt", "n/a.txt"),
        trash(e, "n/a.txt"),
    ),
    "folder into a new folder": lambda e: (mkdir(e, "n"), mv(e, "d", "n/d")),
    "new folder moved": lambda e: (mkdir(e, "n"), mkdir(e, "n/m"), mv(e, "n", "d/n")),
    "moved into a new folder, moved whole": lambda e: (
        mkdir(e, "n"),
        mv(e, "a.txt", "n/a.txt"),
        mv(e, "n", "d/k"),
    ),
    "new folder under the old name": lambda e: (
        mv(e, "d", "k"),
        mkdir(e, "d"),
        mv(e, "k/i.txt", "d/i.txt"),
    ),
    "write then rename": lambda e: (write(e, "w.txt"), mv(e, "w.txt", "v.txt")),
    "write then trash": lambda e: (write(e, "w.txt"), trash(e, "w.txt")),
    "write into a folder, rename the folder": lambda e: (
        mkdir(e, "n"),
        write(e, "n/w.txt"),
        mv(e, "n", "m"),
    ),
}


@pytest.fixture
def small(env) -> Path:
    (env.root / "a.txt").write_text("orig")
    (env.root / "d").mkdir()
    (env.root / "d" / "i.txt").write_text("in")
    return env.root


@pytest.mark.parametrize("name", list(CHAINS))
def test_a_chain_of_changes_goes_back(env, small, bin_, name):
    before = tree(small)
    CHAINS[name](env)
    obs = take_back(env)
    assert obs.ok and obs.verified, obs.error or obs.data
    assert tree(small) == before and obs.data["left_alone"] == []


def random_changes(env, seed: int) -> None:
    """Writes, moves, renames, rules, joins and deletes on a small tree; the refused ones are
    part of the test."""
    pick, root = random.Random(seed), env.root
    for folder in ("p", "q", "p/r"):
        (root / folder).mkdir()
    for i in range(8):
        (root / pick.choice(["", "p", "q", "p/r"]) / f"f{i}.txt").write_text(f"orig{i}\n")
    yield
    for step in range(22):
        files = sorted(p for p in root.rglob("*") if p.is_file())
        dirs = [root, *sorted(p for p in root.rglob("*") if p.is_dir())]
        kind = pick.choice(
            ["new", "over", "over", "mkdir", "move", "move", "movedir", "rule", "trash", "join"]
        )
        folder, file = pick.choice(dirs), pick.choice(files) if files else None
        name = pick.choice(["f1.txt", "f2.txt", "x.txt", "y.txt", "Z.txt"])
        call = None
        if kind == "new":
            call = "fs.write_text", {"path": str(folder / name), "text": f"n{step}\n"}
        elif kind == "over" and file:
            text = pick.choice(["same\n", f"o{step}\n"])
            call = "fs.overwrite_text", {"path": str(file), "text": text}
        elif kind == "mkdir":
            path = folder / pick.choice("abc") / pick.choice("de")
            call = "fs.make_dir", {"path": str(path), "parents": True}
        elif kind == "move" and file:
            call = "fs.move", {"src": str(file), "dst": str(folder / name)}
        elif kind == "movedir" and len(dirs) > 1:
            dst = folder / pick.choice("mnop")
            call = "fs.move", {"src": str(pick.choice(dirs[1:])), "dst": str(dst)}
        elif kind == "rule":
            to = pick.choice(["s/{name}{ext}", "{n}-{name}{ext}", "{year}/{name}{ext}"])
            call = "fs.move_by_rule", {"folder": str(folder), "pattern": "*.txt", "to": to}
        elif kind == "trash" and file:
            call = "fs.trash", {"path": str(file)}
        elif kind == "join":
            out = str(folder / name)
            call = "fs.join_files", {
                "folder": str(folder), "pattern": "*.txt", "out": out, "kind": "text"
            }  # fmt: skip
        if call:
            env.run(*call, task_id=TASK)


@pytest.mark.parametrize("seed", [0, 1, 2, 3, 5, 8, 13, 21, 111])
def test_random_changes_all_go_back(env, bin_, seed):
    changes = random_changes(env, seed)
    next(changes)
    before = tree(env.root)
    next(changes, None)
    obs = take_back(env)
    assert obs.ok and obs.verified, obs.error or obs.data
    assert tree(env.root) == before and obs.data["left_alone"] == []
    assert not take_back(env).ok and tree(env.root) == before


@pytest.mark.parametrize(
    ("how", "seed"),
    [(how, seed) for how in ("stop", "fail", "kill") for seed in (2, 5, 13)] + [("fail", 111)],
)
def test_an_undo_that_is_cut_short_can_be_finished(env, bin_, monkeypatch, seed, how):
    changes = random_changes(env, seed)
    next(changes)
    before = tree(env.root)
    next(changes, None)
    cut_at, calls = random.Random(seed).randrange(2, 8), []
    step = undo_tool._do_step

    class Killed(BaseException):
        pass

    def cut(*args):
        calls.append(1)
        if len(calls) != cut_at:
            return step(*args)
        if how == "fail":
            raise OSError("made-up failure")
        done = step(*args)
        if how == "kill":
            raise Killed
        env.executor.cancel.cancel()
        return done

    with monkeypatch.context() as during:
        during.setattr(undo_tool, "_do_step", cut)
        if how == "kill":  # a dead process takes nothing out of its journals
            during.setattr(undo_tool, "_drop", lambda finished: None)
            with pytest.raises(Killed):
                take_back(env)
        else:
            assert not take_back(env).ok
    env.executor.cancel = CancelToken()
    obs = take_back(env)
    assert obs.ok and tree(env.root) == before, obs.error or obs.data


def test_an_older_step_does_not_move_what_a_failed_newer_step_left(env, bin_, monkeypatch):
    """A289: `b` still holds Ghost's new file, so it is not what goes back to `a`."""
    (env.root / "a").write_text("OWNER ORIGINAL")
    mv(env, "a", "b")
    mv(env, "b", "c")
    write(env, "b", "ghost")

    def no(path):
        raise ghost_platform.RecycleRefused("Windows asked a question")

    recycle = ghost_platform.recycle
    monkeypatch.setattr(ghost_platform, "recycle", no)
    obs = take_back(env)
    assert not obs.ok and len(obs.data["failed"]) == 1, obs.data
    assert "2 step(s) not tried" in obs.error
    assert not (env.root / "a").exists() and (env.root / "c").read_text() == "OWNER ORIGINAL"
    monkeypatch.setattr(ghost_platform, "recycle", recycle)
    obs = take_back(env)  # the records are all still there
    assert obs.ok and tree(env.root) == {"a": b"OWNER ORIGINAL"}, obs.data


def after_first_step(monkeypatch, act) -> None:
    real = undo_tool._do_step

    def step(planned, i, ctx, *more):
        out = real(planned, i, ctx, *more)
        if i == 0:
            act()
        return out

    monkeypatch.setattr(undo_tool, "_do_step", step)


def test_a_file_saved_while_the_undo_runs_is_not_moved(env, bin_, monkeypatch):  # A289
    (env.root / "a").write_text("orig")
    (env.root / "x").write_text("x")
    mv(env, "a", "b")
    mv(env, "x", "y")

    def owner_saves():
        os.rename(env.root / "b", env.root / "mine")
        (env.root / "b").write_text("OWNER NEW")

    after_first_step(monkeypatch, owner_saves)
    obs = take_back(env)
    assert not obs.ok and len(obs.data["failed"]) == 1, obs.data
    assert not (env.root / "a").exists() and (env.root / "b").read_text() == "OWNER NEW"


@pytest.mark.parametrize("how", ["stop", "failing step", "crash before the journals"])
def test_after_a_replacement_went_back_the_older_move_still_can(env, bin_, monkeypatch, how):
    """A282: the old version is a new file; the move before it must still know it."""
    (env.root / "a").write_text("orig")
    mv(env, "a", "b")
    over(env, "b")
    with monkeypatch.context() as m:
        if how == "stop":
            after_first_step(m, env.cancel.cancel)
        elif how == "failing step":

            def stuck(src, dst):
                raise PermissionError("held open")

            real = os.rename
            m.setattr(
                os, "rename", lambda s, d: stuck(s, d) if str(d).endswith("a") else real(s, d)
            )
        else:  # the old bytes are back, nothing else was saved
            m.setattr(undo_tool, "_drop", lambda finished: None)
            m.setattr(undo, "rebase", lambda *a: None)
            after_first_step(m, env.cancel.cancel)
        obs = take_back(env)
        assert not obs.ok and (env.root / "b").read_text() == "orig", obs.data
    env.executor.cancel = CancelToken()
    obs = take_back(env)
    assert obs.ok and tree(env.root) == {"a": b"orig"}, obs.error or obs.data


def test_after_stop_the_undo_says_what_already_went_back(env, bin_, monkeypatch):  # A291
    for name in "abc":
        (env.root / name).write_text(name)
        mv(env, name, name + "2")
    after_first_step(monkeypatch, env.cancel.cancel)
    obs = take_back(env)
    assert obs.status == "cancelled" and obs.data["undone"] == 1 and obs.verified, obs
    assert "1 change(s) had already been taken back" in obs.error
    assert str(env.root / "c") in obs.error and env.rows()[-1]["verified"] == 1


def test_a_deleted_file_whose_folder_is_gone_is_not_promised(env, bin_):  # A298
    (env.root / "d").mkdir()
    (env.root / "d" / "a").write_text("a")
    trash(env, "d/a")
    (env.root / "d").rmdir()
    obs = take_back(env)
    assert not obs.ok and "the folder it was in is gone" in obs.error
    assert env.approver.requests[-1].tool != "undo.apply"


def test_records_of_an_older_form_do_not_stop_an_undo(env, bin_):
    (env.root / "a").write_text("orig")
    mv(env, "a", "b")
    folder = env.data / "undo" / TASK
    (folder / "20260101T000000000000Z-ab.json").write_text('{"path": "x", "time": "y"}')
    log = undo.Journal(env.data, TASK)
    log.add(undo.Replaced(path=str(env.root / "b"), old_sha256="0" * 64, old_size=1,
                          new_sha256=undo.sha256(b"orig"), new_size=4))  # fmt: skip
    obs = take_back(env)
    assert obs.ok and tree(env.root) == {"a": b"orig"}, obs.error
    assert "the old version is not there" in obs.data["left_alone"][0]
    assert any("damaged undo record" in x for x in lines(env))


def test_the_bin_is_checked_again_before_each_delete(env, bin_, monkeypatch):  # A295
    for name in "ab":
        write(env, name)
    calls = []
    refusal, recycle = ghost_platform.recycle_refusal, ghost_platform.recycle
    monkeypatch.setattr(
        ghost_platform, "recycle_refusal", lambda p, s: calls.append("check") or refusal(p, s)
    )
    monkeypatch.setattr(ghost_platform, "recycle", lambda p: calls.append("delete") or recycle(p))
    assert take_back(env).ok
    assert calls[-4:] == ["check", "delete", "check", "delete"]


def test_the_model_is_not_told_where_the_bin_is(env, made, bin_):  # A300
    obs = run(env, "fs.trash", path=str(made / "gone.txt"))
    assert obs.data == {"path": str(made / "gone.txt")}


def test_the_record_of_a_delete_is_replaced_in_one_write(env, made, bin_, monkeypatch):  # A287
    saved = []
    save = undo.save
    monkeypatch.setattr(undo, "save", lambda p, e: saved.append(len(e)) or save(p, e))
    run(env, "fs.trash", path=str(made / "gone.txt"))
    assert saved == [1, 1]


# --- fs.trash ------------------------------------------------------------------------------------


def test_trash_shows_the_file_and_moves_it_to_the_bin(env, made, bin_):
    path = made / "gone.txt"
    obs = run(env, "fs.trash", path=str(path))
    assert obs.verified and not path.exists() and list(bin_.values()) == [str(path)]
    request = env.approver.requests[-1]
    assert lines(env)[0] == f"move to the Recycle Bin: {path}" and "10 bytes" in lines(env)[1]
    assert request.operations == 1


@pytest.mark.parametrize("name", ["pics", "missing.txt", ".env", "id_rsa"])
def test_trash_refuses_folders_missing_and_secret_files_without_asking(env, made, bin_, name):
    if name in (".env", "id_rsa"):
        (made / name).write_text("k")
    obs = env.run("fs.trash", {"path": str(made / name)})
    assert not obs.ok and not env.approver.requests and bin_ == {}


def test_trash_refuses_outside_the_folders_and_the_folder_itself(env, made, bin_):
    (env.outside / "o.txt").write_text("o")
    for path in (env.outside / "o.txt", made):
        assert not env.run("fs.trash", {"path": str(path)}).ok
    assert not env.approver.requests and (env.outside / "o.txt").exists()


def test_trash_refuses_a_link(env, made, bin_):
    link = made / "link.txt"
    try:
        os.symlink(made / "old.txt", link)
    except OSError:
        pytest.skip("symlinks not permitted here")
    assert not env.run("fs.trash", {"path": str(link)}).ok
    assert (made / "old.txt").exists() and bin_ == {}


def test_trash_refuses_another_file_under_the_same_name(env, made, bin_):
    path, ask = made / "gone.txt", env.approver.ask

    def meanwhile(request):
        os.rename(path, made / "kept.txt")
        path.write_text("another file, longer")
        return ask(request)

    env.approver.ask = meanwhile
    obs = env.run("fs.trash", {"path": str(path)})
    assert obs.status == "denied" and path.exists() and bin_ == {}


def test_trash_says_why_the_bin_refuses(env, made, bin_, monkeypatch):
    monkeypatch.setattr(ghost_platform, "recycle_refusal", lambda p, s: "the bin is off")
    obs = env.run("fs.trash", {"path": str(made / "gone.txt")})
    assert not obs.ok and "the bin is off" in obs.error and not env.approver.requests

    def refused(path):
        raise ghost_platform.RecycleRefused("Windows would delete it for good")

    monkeypatch.setattr(ghost_platform, "recycle_refusal", lambda p, s: None)
    monkeypatch.setattr(ghost_platform, "recycle", refused)
    obs = env.run("fs.trash", {"path": str(made / "gone.txt")})
    assert not obs.ok and "for good" in obs.error and (made / "gone.txt").exists()
    assert not undo.has_changes(env.data, "cli")


def facts(**kw):
    values = {
        "drive_type": 3,
        "has_bin": True,
        "used_bytes": 100,
        "max_mb": 1,
        "switched_off": False,
        "attributes": 0,
    }
    return ghost_platform.BinFacts(**(values | kw))


@pytest.mark.parametrize(
    ("kw", "size", "path", "refused"),
    [
        ({}, (1 << 20) - 100, r"C:\a", False),
        ({}, (1 << 20) - 99, r"C:\a", True),
        ({"drive_type": 4}, 1, r"C:\a", True),
        ({"has_bin": False}, 1, r"C:\a", True),
        ({"max_mb": None}, 1, r"C:\a", True),
        ({"switched_off": True}, 1, r"C:\a", True),
        ({"attributes": 0x1000}, 1, r"C:\a", True),
        ({"attributes": 0x400000}, 1, r"C:\a", True),
        ({}, 1, "C:\\" + "a" * 260, True),
    ],
)
def test_the_bin_refusal_rules(kw, size, path, refused):
    assert (ghost_platform.bin_refusal(facts(**kw), path, size) is not None) is refused


# --- the command ---------------------------------------------------------------------------------


def test_ghost_undo_says_where_it_stopped(env, made, bin_, monkeypatch, capsys):
    run(env, "fs.move", src=str(made / "old.txt"), dst=str(made / "n.txt"))
    monkeypatch.setenv("GHOST_DATA_DIR", str(env.data))
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", json.dumps([str(made)]))
    monkeypatch.setattr("ghost.__main__.CliApprover", lambda **kw: FakeApprover())

    def stuck(*args, **kwargs):
        raise PermissionError("held open")

    monkeypatch.setattr(os, "rename", stuck)
    assert main(["undo"]) == 1
    out = capsys.readouterr().out
    assert "FAILED: move" in out and "0 step(s) not tried" in out and "undo again" in out


def test_ghost_undo_takes_back_the_latest_task_after_a_yes(env, made, bin_, monkeypatch, capsys):
    run(env, "fs.move", src=str(made / "old.txt"), dst=str(made / "n.txt"))
    monkeypatch.setenv("GHOST_DATA_DIR", str(env.data))
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", json.dumps([str(made)]))
    monkeypatch.setattr("ghost.__main__.CliApprover", lambda **kw: FakeApprover(False))
    assert main(["undo"]) == 3 and (made / "n.txt").exists()
    monkeypatch.setattr("ghost.__main__.CliApprover", lambda **kw: FakeApprover())
    assert main(["undo", TASK]) == 0 and (made / "old.txt").exists()
    assert "Took back 1 change(s)." in capsys.readouterr().out
    assert main(["undo"]) == 0
    assert "Nothing to undo" in capsys.readouterr().out
