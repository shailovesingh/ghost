"""The fs.* tools, driven through the executor on tmp_path trees."""

import os
import sys
from types import SimpleNamespace

import pytest

from ghost.tools import filesystem as fs_mod
from ghost.tools.base import Interrupted

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="needs junctions")


def names(obs):
    return [e["name"] for e in obs.data["entries"]]


# --- list_dir / file_info / sys.info ----------------------------------------------------


def test_list_dir(env):
    (env.root / "b.txt").write_text("hello")
    (env.root / "A").mkdir()
    (env.root / ".hidden").write_text("")
    obs = env.run("fs.list_dir", {"path": str(env.root)})
    assert obs.ok and obs.verified is None and names(obs) == ["A", "b.txt"]
    by_name = {e["name"]: e for e in obs.data["entries"]}
    assert by_name["A"]["type"] == "dir" and by_name["b.txt"]["size"] == 5
    shown = env.run("fs.list_dir", {"path": str(env.root), "include_hidden": True})
    assert ".hidden" in names(shown)
    assert env.approver.requests == []  # R0: never asks


def test_list_dir_limit_and_errors(env):
    for i in range(5):
        (env.root / f"f{i}").write_text("")
    obs = env.run("fs.list_dir", {"path": str(env.root), "limit": 2})
    assert len(obs.data["entries"]) == 2 and obs.data["truncated"] is True
    (env.root / "file").write_text("")
    assert "not a directory" in env.run("fs.list_dir", {"path": str(env.root / "file")}).error
    assert "does not exist" in env.run("fs.list_dir", {"path": str(env.root / "zzz")}).error


def test_file_info(env):
    (env.root / "a.txt").write_text("12345")
    obs = env.run("fs.file_info", {"path": str(env.root / "a.txt")})
    assert obs.ok and obs.data["size"] == 5 and obs.data["type"] == "file"
    assert obs.data["is_link"] is False
    assert env.run("fs.file_info", {"path": str(env.root)}).data["type"] == "dir"


def test_sys_info(env):
    obs = env.run("sys.info", {})
    assert obs.ok and "platform" in obs.data and "disks" in obs.data


# --- find_files -------------------------------------------------------------------------


def make_tree(env):
    (env.root / "sub" / "deep").mkdir(parents=True)
    for rel in ["a.pdf", "b.txt", "sub/c.pdf", "sub/deep/d.PDF", "sub/e.txt"]:
        (env.root / rel).write_text("x")


def found(obs):
    return sorted(
        os.path.relpath(m["path"], obs.data["root"]).replace("\\", "/") for m in obs.data["matches"]
    )


def test_find_files_recursive_and_flat(env):
    make_tree(env)
    deep = env.run("fs.find_files", {"root": str(env.root), "pattern": "*.pdf"})
    expected = ["a.pdf", "sub/c.pdf"] + (["sub/deep/d.PDF"] if sys.platform == "win32" else [])
    assert deep.ok and found(deep) == expected
    flat = env.run("fs.find_files", {"root": str(env.root), "pattern": "*.pdf", "recursive": False})
    assert found(flat) == ["a.pdf"]
    dirs = env.run("fs.find_files", {"root": str(env.root), "pattern": "dee*"})
    assert [m["type"] for m in dirs.data["matches"]] == ["dir"]


def test_find_files_limit_and_pattern_rules(env):
    make_tree(env)
    obs = env.run("fs.find_files", {"root": str(env.root), "pattern": "*", "limit": 2})
    assert len(obs.data["matches"]) == 2 and obs.data["truncated"] is True
    bad = env.run("fs.find_files", {"root": str(env.root), "pattern": "sub/*.pdf"})
    assert not bad.ok and "separators" in bad.error


def test_find_files_honours_cancel_with_partial_results(env):
    make_tree(env)
    env.cancel.cancel()
    args = fs_mod.FindFilesArgs(root=str(env.root), pattern="*")
    with pytest.raises(Interrupted) as e:
        fs_mod._find_files(args, env.ctx())
    assert e.value.reason == "cancelled" and e.value.data["truncated"] is True


@windows_only
def test_find_files_does_not_enter_a_junction(env):
    import _winapi

    (env.outside / "loot.pdf").write_text("secret")
    _winapi.CreateJunction(str(env.outside), str(env.root / "junc"))
    (env.root / "ok.pdf").write_text("x")
    obs = env.run("fs.find_files", {"root": str(env.root), "pattern": "*.pdf"})
    assert found(obs) == ["ok.pdf"]
    # naming the junction as the root is denied outright: it resolves outside the roots
    assert (
        env.run("fs.find_files", {"root": str(env.root / "junc"), "pattern": "*"}).status
        == "denied"
    )


def test_find_files_skips_protected_files(env):
    (env.root / "keys.pem").write_text("x")
    (env.root / "a.pem2").write_text("x")
    obs = env.run("fs.find_files", {"root": str(env.root), "pattern": "*.pem"})
    assert obs.data["matches"] == [] and obs.data["skipped_by_policy"] == 1


# --- read_text --------------------------------------------------------------------------


def test_read_text_cap_and_truncation(env):
    (env.root / "big.txt").write_text("a" * 100)
    obs = env.run("fs.read_text", {"path": str(env.root / "big.txt"), "max_bytes": 10})
    assert (
        obs.data["text"] == "a" * 10 and obs.data["truncated"] is True and obs.data["size"] == 100
    )
    full = env.run("fs.read_text", {"path": str(env.root / "big.txt")})
    assert full.data["truncated"] is False
    too_big = env.run("fs.read_text", {"path": str(env.root / "big.txt"), "max_bytes": 262145})
    assert too_big.status == "invalid"


def test_read_text_refuses_binary_and_replaces_bad_utf8(env):
    (env.root / "bin.dat").write_bytes(b"MZ\x00\x01\x02")
    obs = env.run("fs.read_text", {"path": str(env.root / "bin.dat")})
    assert not obs.ok and "binary" in obs.error
    (env.root / "latin.txt").write_bytes(b"caf\xe9")
    assert (
        env.run("fs.read_text", {"path": str(env.root / "latin.txt")}).data["text"] == "caf\ufffd"
    )
    assert "not a regular file" in env.run("fs.read_text", {"path": str(env.root)}).error


def test_read_text_refuses_secret_files(env):
    (env.root / ".env").write_text("KEY=1")
    assert env.run("fs.read_text", {"path": str(env.root / ".env")}).status == "denied"


# --- make_dir ---------------------------------------------------------------------------


def test_make_dir(env):
    obs = env.run("fs.make_dir", {"path": str(env.root / "new")})
    assert obs.ok and obs.verified is True and (env.root / "new").is_dir()
    assert env.approver.requests[0].ops == (f"mkdir {env.root / 'new'}",)


def test_make_dir_refuses_existing_and_missing_parent(env):
    (env.root / "exists").mkdir()
    assert "already exists" in env.run("fs.make_dir", {"path": str(env.root / "exists")}).error
    deep = {"path": str(env.root / "x" / "y")}
    assert "parent directory does not exist" in env.run("fs.make_dir", deep).error
    ok = env.run("fs.make_dir", deep | {"parents": True})
    assert ok.ok and (env.root / "x" / "y").is_dir()
    assert env.approver.requests[-1].ops[0].startswith("mkdir -p")


# --- move -------------------------------------------------------------------------------


def move(env, src, dst):
    return env.run("fs.move", {"src": str(env.root / src), "dst": str(env.root / dst)})


def test_move_file_is_verified(env):
    (env.root / "a.txt").write_text("hello")
    obs = move(env, "a.txt", "b.txt")
    assert obs.ok and obs.verified is True
    assert not (env.root / "a.txt").exists() and (env.root / "b.txt").read_text() == "hello"
    assert env.approver.requests[0].ops == (f"move {env.root / 'a.txt'} -> {env.root / 'b.txt'}",)


def test_move_directory_checks_entry_count(env):
    (env.root / "d" / "sub").mkdir(parents=True)
    (env.root / "d" / "f.txt").write_text("x")
    (env.root / "d" / "sub" / "g.txt").write_text("x")
    obs = move(env, "d", "d2")
    assert obs.ok and obs.data["kind"] == "dir" and obs.data["measure"] == 3
    assert (env.root / "d2" / "sub" / "g.txt").exists()


def test_move_refuses_to_overwrite(env):
    (env.root / "a.txt").write_text("A")
    (env.root / "b.txt").write_text("B")
    obs = move(env, "a.txt", "b.txt")
    assert not obs.ok and "already exists" in obs.error
    assert (env.root / "a.txt").read_text() == "A" and (env.root / "b.txt").read_text() == "B"


def test_move_into_existing_directory_is_not_a_nested_move(env):
    (env.root / "a.txt").write_text("A")
    (env.root / "folder").mkdir()
    obs = move(env, "a.txt", "folder")
    assert not obs.ok and "already exists" in obs.error and (env.root / "a.txt").exists()


def test_move_refuses_the_root_itself(env):
    obs = env.run("fs.move", {"src": str(env.root), "dst": str(env.root.parent / "x")})
    assert obs.status == "denied" and "root itself" in obs.error


def test_move_outside_roots_denied_both_ways(env):
    (env.root / "a.txt").write_text("A")
    (env.outside / "o.txt").write_text("O")
    out = env.run("fs.move", {"src": str(env.root / "a.txt"), "dst": str(env.outside / "a.txt")})
    inn = env.run("fs.move", {"src": str(env.outside / "o.txt"), "dst": str(env.root / "o.txt")})
    assert out.status == inn.status == "denied"
    assert (env.root / "a.txt").exists() and (env.outside / "o.txt").exists()
    assert env.approver.requests == []  # denied before anyone is asked


def test_move_missing_source_and_missing_parent(env):
    assert "does not exist" in move(env, "nope.txt", "x.txt").error
    (env.root / "a.txt").write_text("A")
    obs = move(env, "a.txt", "no_such_dir/a.txt")
    assert "destination parent does not exist" in obs.error and (env.root / "a.txt").exists()


def test_cross_volume_moves_are_refused(env, monkeypatch):
    (env.root / "a.txt").write_text("A")
    (env.root / "dstdir").mkdir()
    real_stat = os.stat

    def fake_stat(path, *a, **k):
        st = real_stat(path, *a, **k)
        dev = st.st_dev + 1 if str(path).endswith("dstdir") else st.st_dev
        return SimpleNamespace(st_dev=dev, st_size=st.st_size, st_mode=st.st_mode)

    proxy = SimpleNamespace(**{n: getattr(os, n) for n in dir(os) if not n.startswith("__")})
    proxy.stat = fake_stat
    monkeypatch.setattr(fs_mod, "os", proxy)
    obs = move(env, "a.txt", "dstdir/a.txt")
    assert not obs.ok and "cross-volume" in obs.error and (env.root / "a.txt").exists()


def test_move_reports_os_errors(env, monkeypatch):
    (env.root / "a.txt").write_text("A")

    def deny(s, d):
        raise PermissionError("in use")

    monkeypatch.setattr(fs_mod.os, "rename", deny)
    obs = move(env, "a.txt", "b.txt")
    assert not obs.ok and "move failed" in obs.error and "in use" in obs.error


# --- move_batch -------------------------------------------------------------------------


def batch(env, pairs):
    moves = [{"src": str(env.root / s), "dst": str(env.root / d)} for s, d in pairs]
    return env.run("fs.move_batch", {"moves": moves})


def test_batch_success_with_one_approval_listing_every_move(env):
    for n in "abc":
        (env.root / f"{n}.txt").write_text(n)
    obs = batch(env, [(f"{n}.txt", f"{n}2.txt") for n in "abc"])
    assert obs.ok and obs.verified is True and len(obs.data["done"]) == 3
    assert obs.data["failed"] == [] and obs.data["skipped"] == []
    assert len(env.approver.requests) == 1 and len(env.approver.requests[0].ops) == 3
    assert all((env.root / f"{n}2.txt").exists() for n in "abc")


def test_batch_stops_at_first_failure_without_rollback(env):
    for n in "abc":
        (env.root / f"{n}.txt").write_text(n)
    (env.root / "b2.txt").write_text("in the way")
    obs = batch(env, [("a.txt", "a2.txt"), ("b.txt", "b2.txt"), ("c.txt", "c2.txt")])
    assert not obs.ok and obs.status == "error" and "move 1 failed" in obs.error
    assert [d["src"] for d in obs.data["done"]] == [str(env.root / "a.txt")]
    assert obs.data["failed"][0]["index"] == 1 and len(obs.data["skipped"]) == 1
    assert (env.root / "a2.txt").exists()  # not rolled back
    assert (env.root / "b.txt").exists() and (env.root / "c.txt").exists()
    assert obs.verified is True  # the one that was done is intact


def test_batch_with_an_outside_item_is_denied_before_anything_moves(env):
    (env.root / "a.txt").write_text("a")
    moves = [
        {"src": str(env.root / "a.txt"), "dst": str(env.root / "a2.txt")},
        {"src": str(env.root / "a2.txt"), "dst": str(env.outside / "x.txt")},
    ]
    obs = env.run("fs.move_batch", {"moves": moves})
    assert obs.status == "denied" and "moves[1].dst" in obs.error
    assert (env.root / "a.txt").exists() and env.approver.requests == []


def test_batch_size_limits(env):
    assert env.run("fs.move_batch", {"moves": []}).status == "invalid"
    many = [{"src": "a", "dst": "b"}] * 101
    assert env.run("fs.move_batch", {"moves": many}).status == "invalid"
    extra = [{"src": "a", "dst": "b", "mode": "overwrite"}]
    assert env.run("fs.move_batch", {"moves": extra}).status == "invalid"


# --- review round 1 -----------------------------------------------------------------------


@windows_only
def test_move_directory_with_junction_loop_counts_the_junction_once(env):
    import _winapi

    (env.root / "d" / "sub").mkdir(parents=True)
    (env.root / "d" / "f.txt").write_text("x")
    # two junctions back to the parent: following them would never terminate
    _winapi.CreateJunction(str(env.root / "d"), str(env.root / "d" / "sub" / "loop"))
    _winapi.CreateJunction(str(env.root / "d"), str(env.root / "d" / "loop2"))
    obs = move(env, "d", "d2")
    assert obs.ok and obs.verified is True
    assert obs.data["measure"] == 4  # sub, f.txt, loop2, sub/loop


def test_measure_honours_cancel(env):
    (env.root / "d").mkdir()
    env.cancel.cancel()
    with pytest.raises(Interrupted):
        fs_mod._measure(env.root / "d", env.ctx())
    assert fs_mod._measure(env.root / "d") == ("dir", 0)  # verification never aborts
