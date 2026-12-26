"""The tools for many files (9d): `fs.move_by_rule`, `fs.join_files`, and sorting in
`fs.find_files`. Everything runs through the real executor on made-up files in `tmp_path`."""

import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from conftest import FakeApprover

from ghost.agent.messages import observation_content
from ghost.executor import Executor
from ghost.security.approval import reminder, wait_seconds
from ghost.security.paths import PathDenied, listed_entries, many_paths, resolve_in_roots
from ghost.tools import filesystem as fs_mod
from ghost.tools import many_files
from ghost.tools.base import Interrupted, ToolError

MARCH = datetime(2026, 3, 5, 12, 0).timestamp()
APRIL = datetime(2026, 4, 9, 12, 0).timestamp()


def make(folder: Path, name: str, content: str | bytes = "x", mtime: float = MARCH) -> Path:
    path = folder / name
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def box(env):
    """A folder inside the allowed root (the root itself holds nothing else)."""
    folder = env.root / "box"
    folder.mkdir()
    return folder


def tree(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*"))


def rule(env, folder, to, pattern="*"):
    return env.run("fs.move_by_rule", {"folder": str(folder), "pattern": pattern, "to": to})


def join(env, folder, out="all.txt", pattern="*.txt", kind="text"):
    return env.run(
        "fs.join_files",
        {"folder": str(folder), "pattern": pattern, "out": str(folder / out), "kind": kind},
    )


class Meanwhile(FakeApprover):
    """Says yes after the world has changed."""

    def __init__(self, change):
        super().__init__()
        self.change = change

    def ask(self, request):
        self.change()
        return super().ask(request)


# --- the rule -------------------------------------------------------------------------------


def test_every_field_and_new_folders_in_one_question(env, box):
    make(box, "b.txt", mtime=APRIL)
    make(box, "A.txt")
    obs = rule(env, box, "{year}/{year}-{month}/{date} {n} {name}{ext}")
    assert obs.ok and obs.verified is True, obs.error
    assert tree(box) == [
        "2026",
        "2026/2026-03",
        "2026/2026-03/2026-03-05 01 A.txt",
        "2026/2026-04",
        "2026/2026-04/2026-04-09 02 b.txt",
    ]
    (request,) = env.approver.requests
    lines = list(request.ops)
    assert lines[0].startswith(f"2 file(s) in {box}: rule ")
    assert "day the file was last changed" in lines[1]
    new = [box / "2026", box / "2026" / "2026-03", box / "2026" / "2026-04"]
    assert lines[2:5] == [f"create the folder {d}" for d in new]
    assert lines[5:] == [
        f"move {box / 'A.txt'} -> {new[1] / '2026-03-05 01 A.txt'}",
        f"move {box / 'b.txt'} -> {new[2] / '2026-04-09 02 b.txt'}",
    ]
    assert obs.data["moved"] == 2 and obs.data["not_moved"] == 0
    (row,) = env.rows()
    assert (row["status"], row["approved"], row["verified"]) == ("ok", 1, 1)


def test_a_file_name_is_data_never_a_template(env, box):
    make(box, "{n} {ext} ..{date}.txt")
    make(box, "50% {name}.txt")
    assert rule(env, box, "new {name}{ext}").ok
    assert tree(box) == ["new 50% {name}.txt", "new {n} {ext} ..{date}.txt"]


@pytest.mark.parametrize(
    "to",
    [
        "{size}{ext}",
        "{name!r}{ext}",
        "{name:>9}{ext}",
        "{name.__class__}{ext}",
        "{name{ext}",
        "name}{ext}",
        "../{name}{ext}",
        "a/../../{name}{ext}",
        "./{name}{ext}",
        "/{name}{ext}",
        "\\\\host\\share\\{name}{ext}",
        "C:\\{name}{ext}",
        "a//{name}{ext}",
        "{name}{ext}:stream",
        "{ext}/{ext}",  # for a file without an ending this would be an empty name
        "a" * 201,
    ],
)
def test_a_template_that_is_not_a_plain_path_inside_is_refused(env, box, to):
    make(box, "plain")
    obs = rule(env, box, to)
    assert not obs.ok and obs.status in ("error", "invalid"), obs
    assert tree(box) == ["plain"] and env.approver.requests == []


@pytest.mark.parametrize(
    "to", ["{name}.exe", "{name}", "{name}{ext}.exe", "{ext}x{ext}.bat", "{name}{ext} "]
)
def test_the_ending_of_a_file_cannot_be_changed(env, box, to):
    make(box, "photo.jpg")
    obs = rule(env, box, to)
    assert not obs.ok and tree(box) == ["photo.jpg"] and env.approver.requests == []


@pytest.mark.parametrize(
    ("names", "to", "word"),
    [
        (["a.txt", "b.txt"], "same{ext}", "same name"),
        (["a.txt", "B.txt"], "{year}/Same{ext}", "same name"),
        (["a.txt", "x-a.txt"], "x-{name}{ext}", "already exists"),  # a chain: never overwritten
        (["holiday-02.txt", "z.txt"], "holiday-{n}{ext}", "already exists"),  # a swap
        (["a.txt"], "A{ext}", "upper and lower case"),
        (["a.txt"], "{name}{ext}", "nothing to do"),
        (["a.txt", "sub"], "sub/{name}{ext}", "a folder is needed"),
        (["a.txt"], "a.txt/{name}{ext}", "a folder is needed"),
    ],
)
def test_names_that_cannot_work_offer_nothing(env, box, names, to, word):
    for name in names:
        make(box, name, name)
    obs = rule(env, box, to, pattern="*" if "sub" not in names else "a*")
    assert not obs.ok and obs.status == "error" and word in obs.error, obs.error
    assert obs.error.startswith("not run: ") and env.approver.requests == []
    assert {n: (box / n).read_text() for n in names} == {n: n for n in names}


def test_files_already_named_so_are_left_and_counted(env, box):
    make(box, "holiday-01.txt")
    make(box, "z.txt")
    assert rule(env, box, "holiday-{n}{ext}").ok
    assert tree(box) == ["holiday-01.txt", "holiday-02.txt"]
    assert "left as they are: 1 file(s) already named so" in env.approver.requests[0].ops


def test_200_files_in_order_of_name_but_not_201(env, box):
    for i in range(200):
        make(box, f"f{i:03d}.txt")
    make(box, "other.log")
    make(box, "f200.txt")
    obs = rule(env, box, "{n}{ext}", "*.txt")
    assert not obs.ok and "201 files match" in obs.error and env.approver.requests == []
    (box / "f200.txt").unlink()
    obs = rule(env, box, "{n}{ext}", "*.txt")
    assert obs.ok and obs.data["moved"] == 200, obs.error
    assert (box / "001.txt").exists() and (box / "200.txt").exists()
    assert (box / "other.log").exists()
    assert len([x for x in env.approver.requests[0].ops if x.startswith("move ")]) == 200


def test_only_files_directly_in_the_folder(env, box):
    (box / "sub").mkdir()
    make(box / "sub", "deep.txt")
    make(box, "top.txt")
    assert rule(env, box, "new {name}{ext}").ok
    assert tree(box) == ["new top.txt", "sub", "sub/deep.txt"]
    for pattern in ("sub/*", "nothing*"):
        assert not rule(env, box, "x {name}{ext}", pattern).ok


def link_folder(target: Path, link: Path) -> None:
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link)


def test_links_are_left_out_and_counted(env, box):
    link_folder(env.outside, box / "link.txt")
    make(box, "a.txt")
    assert rule(env, box, "new {name}{ext}").ok
    assert "left out: 1 link(s)" in env.approver.requests[0].ops
    assert (box / "new a.txt").exists() and os.path.lexists(box / "link.txt")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file attributes")
def test_hidden_and_system_files_are_left_out_and_counted(env, box):
    make(box, "desktop.ini")
    make(box, "a.txt")
    subprocess.run(["attrib", "+s", "+h", str(box / "desktop.ini")], check=True)
    assert rule(env, box, "{year}/{name}{ext}").ok
    assert "left out: 1 hidden or system file(s)" in env.approver.requests[0].ops
    assert tree(box) == ["2026", "2026/a.txt", "desktop.ini"]


@pytest.mark.parametrize(
    ("name", "to"),
    [
        ("a.txt", ".ssh/{name}{ext}"),
        ("a.ini", "desktop{ext}"),
        ("a.key", "moved {name}{ext}"),  # a secret as the source
        ("a.txt", "CON{ext}"),
        ("a.txt", "x./{name}{ext}"),
    ],
)
def test_every_worked_out_path_passes_the_policy(env, box, name, to):
    make(box, name)
    obs = rule(env, box, to)
    assert obs.status in ("denied", "error") and not obs.ok, obs
    assert tree(box) == [name] and env.approver.requests == []


def test_a_denied_target_is_a_denial_by_the_policy(env, box):
    make(box, "a.txt")
    obs = rule(env, box, ".aws/{name}{ext}")
    assert obs.status == "denied" and obs.denied_by == "policy" and "credential" in obs.error


def test_a_rule_cannot_leave_the_folder_through_a_link(env, box):
    link_folder(env.outside, box / "way")
    (env.root / "other").mkdir()
    link_folder(env.root / "other", box / "near")
    make(box, "a.txt")
    for to in ("way/{name}{ext}", "near/{name}{ext}"):
        obs = rule(env, box, to, "*.txt")
        assert not obs.ok and "leads out of the folder" in obs.error, obs.error
    assert not list(env.outside.glob("*.txt")) and env.approver.requests == []


@pytest.mark.parametrize(
    "change",
    [
        lambda box: make(box, "c.txt"),
        lambda box: (box / "b.txt").unlink(),
        lambda box: os.utime(box / "a.txt", (APRIL, APRIL)),  # another date, another name
        lambda box: (box / "2026-03-05 a.txt").write_text("in the way"),
        lambda box: (box / "a.txt").rename(box / "a2.txt"),
    ],
    ids=["a file is added", "one is removed", "a date changes", "a target appears", "renamed"],
)
def test_a_folder_that_changes_during_the_question_is_refused(env, box, change):
    make(box, "a.txt")
    make(box, "b.txt")
    before = None

    def meanwhile():
        nonlocal before
        change(box)
        before = tree(box)

    env.executor.approver = Meanwhile(meanwhile)
    obs = rule(env, box, "{date} {name}{ext}")
    assert obs.status == "denied" and "changed while" in obs.error, obs.error
    assert tree(box) == before
    assert env.rows()[-1]["approved"] == 0


def test_the_tool_acts_only_on_approved_lines(env, box):
    make(box, "a.txt")
    args = many_files.MoveByRuleArgs(folder=str(box), pattern="*", to="x {name}{ext}")
    decided = {
        "plan.moves[0].src": str(box / "a.txt"),
        "plan.moves[0].dst": str(box / "x a.txt"),
    }
    ctx = env.ctx(decided=decided, approved=(f"move {box / 'a.txt'} -> {box / 'y a.txt'}",))
    with pytest.raises(many_files.ToolError, match="not the list you approved"):
        many_files._move_by_rule(args, ctx)
    assert tree(box) == ["a.txt"]


def test_a_partial_failure_says_what_was_done_and_what_was_not(env, box, monkeypatch):
    for name in ("a.txt", "b.txt", "c.txt"):
        make(box, name)
    real, count = os.rename, []

    def fails_the_second(src, dst):
        count.append(1)
        if len(count) == 2:
            raise OSError("in use")
        real(src, dst)

    monkeypatch.setattr(os, "rename", fails_the_second)
    obs = rule(env, box, "s/{name}{ext}")
    assert obs.status == "error" and obs.verified is True
    assert "1 of 3 files were moved, the other 2 were not" in obs.error and "b.txt" in obs.error
    assert "1 folder(s) were created" in obs.error
    assert (obs.data["moved"], obs.data["not_moved"]) == (1, 2)
    assert tree(box) == ["b.txt", "c.txt", "s", "s/a.txt"]


def test_stop_in_the_middle(env, box, monkeypatch):
    for name in ("a.txt", "b.txt", "c.txt"):
        make(box, name)
    real = os.rename

    def then_stop(src, dst):
        real(src, dst)
        env.cancel.cancel()

    monkeypatch.setattr(os, "rename", then_stop)
    obs = rule(env, box, "new {name}{ext}")
    assert obs.status == "cancelled" and "1 of 3 files were moved" in obs.error
    assert tree(box) == ["b.txt", "c.txt", "new a.txt"]


def test_a_no_changes_nothing(env, box):
    make(box, "a.txt")
    env.approver.approve = False
    obs = rule(env, box, "new/{name}{ext}")
    assert obs.status == "denied" and tree(box) == ["a.txt"]


# --- joining --------------------------------------------------------------------------------


def test_text_files_are_joined_with_bom_and_missing_newline_handled(env, box):
    a = make(box, "a.txt", "﻿one\r\ntwo")
    b = make(box, "b.txt", "﻿three\r\n")
    make(box, "c.txt", "")
    make(box, "d.txt", "four")
    obs = join(env, box)
    assert obs.ok and obs.verified is True, obs.error
    out = (box / "all.txt").read_bytes()
    assert out == "﻿one\r\ntwo\r\nthree\r\nfour\r\n".encode()
    assert obs.data == {
        "path": str(box / "all.txt"),
        "files": 4,
        "bytes": len(out),
        "lines": 4,
    }
    assert a.read_bytes().endswith(b"two") and b.read_bytes().endswith(b"three\r\n")
    lines = list(env.approver.requests[0].ops)
    assert lines[0].startswith(f"join 4 text file(s) in {box} into the new file ")
    assert lines[1].startswith(f"the new file: {len(out)} bytes, 4 line(s), SHA-256 ")
    assert lines[-4:] == [f"source {box / n}" for n in ("a.txt", "b.txt", "c.txt", "d.txt")]


def test_csv_keeps_the_header_once_with_quotes_and_line_breaks_in_fields(env, box):
    make(box, "a.csv", 'name,"note, long"\n"x","two\nlines ""q"""\n')
    make(box, "b.csv", '"name","note, long"\ny,z')
    obs = join(env, box, "all.csv", "*.csv", "csv")
    assert obs.ok, obs.error
    assert (box / "all.csv").read_bytes() == (b'name,"note, long"\n"x","two\nlines ""q"""\ny,z\n')
    assert "the header line is kept once" in env.approver.requests[0].ops
    assert obs.data["lines"] == 4


@pytest.mark.parametrize(
    ("second", "word"),
    [
        ("SECRET-HEADER,b\n1,2\n", "different header line than a.csv"),
        ("", "no header line"),
        ("\n1,2\n", "no header line"),
        ('h,b\n"SECRET-OPEN QUOTE\n', "not valid comma-separated CSV"),
        (b"h,b\nSECRET\xff\n", "not UTF-8"),
        (b"h,b\nSECRET\x00\n", "binary file"),
    ],
)
def test_a_file_that_does_not_fit_is_named_and_its_text_is_not_shown(env, box, second, word):
    make(box, "a.csv", "h,b\n1,2\n")
    make(box, "b.csv", second)
    obs = join(env, box, "all.csv", "*.csv", "csv")
    assert obs.status == "error" and word in obs.error and "b.csv" in obs.error, obs.error
    assert "SECRET" not in obs.error and not (box / "all.csv").exists()
    assert "SECRET" not in json.dumps(env.rows()) and env.approver.requests == []


def test_the_content_reaches_neither_the_result_nor_the_audit_log(env, box):
    make(box, "a.txt", "VERY-PRIVATE-TEXT\n")
    obs = join(env, box)
    assert obs.ok
    assert "VERY-PRIVATE" not in obs.model_dump_json() + json.dumps(env.rows())
    assert "VERY-PRIVATE" not in "\n".join(env.approver.requests[0].ops)


def test_join_never_replaces_and_stays_inside(env, box):
    make(box, "a.txt")
    make(box, "all.txt", "old")
    obs = join(env, box)
    assert obs.status == "error" and "never replaces" in obs.error
    assert (box / "all.txt").read_text() == "old"
    for out in (env.outside / "o.txt", box / ".env", box / "desktop.ini"):
        obs = env.run(
            "fs.join_files",
            {"folder": str(box), "pattern": "a*", "out": str(out), "kind": "text"},
        )
        assert obs.status == "denied" and not out.exists(), out
    assert env.approver.requests == []


@pytest.mark.parametrize("name", [".env", "id_rsa", "server.pem"])
def test_a_secret_cannot_be_joined_into_a_harmless_file(env, box, name):
    make(box, name, "KEY-TEXT")
    obs = join(env, box, "harmless.txt", name)
    assert obs.status == "denied" and "secret" in obs.error
    assert not (box / "harmless.txt").exists() and env.approver.requests == []


def test_join_limits(env, box, monkeypatch):
    for i in range(201):
        make(box, f"{i:03d}.txt")
    assert "201 files match" in join(env, box).error
    monkeypatch.setattr(many_files, "MAX_JOIN_BYTES", 100)
    obs = join(env, box, pattern="00*")
    assert obs.ok
    make(box, "big1", "x" * 60)
    make(box, "big2", "x" * 60)
    assert "larger than 100 bytes" in join(env, box, "o.txt", "big*").error


@pytest.mark.parametrize(
    "change",
    [
        lambda box: (box / "a.txt").write_text("CHANGED"),  # same length
        lambda box: make(box, "c.txt"),
        lambda box: (box / "b.txt").unlink(),
        lambda box: (box / "all.txt").write_text("appeared"),
    ],
    ids=["content", "a file is added", "one is removed", "the output appears"],
)
def test_sources_changed_after_the_question_are_refused(env, box, change):
    make(box, "a.txt", "approve")
    make(box, "b.txt", "bb")
    env.executor.approver = Meanwhile(lambda: change(box))
    obs = join(env, box)
    assert obs.status == "denied" and "changed while" in obs.error, obs.error
    out = box / "all.txt"
    assert not out.exists() or out.read_text() == "appeared"


def test_the_join_tool_checks_what_was_approved_itself(env, box):
    make(box, "a.txt", "text")
    args = many_files.JoinFilesArgs(
        folder=str(box), pattern="*", out=str(box / "all.txt"), kind="text"
    )
    ctx = env.ctx(
        decided={"plan.sources[0].path": str(box / "a.txt")},
        approved=(f"source {box / 'a.txt'}",),
    )
    with pytest.raises(many_files.ToolError, match="not the ones you approved"):
        many_files._join_files(args, ctx)
    assert not (box / "all.txt").exists()


def test_a_failure_while_writing_leaves_no_half_file(env, box, monkeypatch):
    make(box, "a.txt")

    calls = []

    def full(fd):
        calls.append(fd)
        if len(calls) > 1:  # the first is the undo record
            raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", full)
    obs = join(env, box)
    assert obs.status == "error" and "could not write" in obs.error
    assert not (box / "all.txt").exists()


# --- find_files -----------------------------------------------------------------------------


def find(env, box, **kw):
    return env.run("fs.find_files", {"root": str(box), "pattern": "*.txt", **kw}).data


def test_sort_looks_at_every_file_before_it_cuts(env, box):
    (box / "zz").mkdir()  # walked last
    make(box, "a.txt", "1")
    make(box, "b.txt", "22", mtime=APRIL)
    make(box / "zz", "big.txt", "x" * 50)
    make(box / "zz", "new.txt", "xx", mtime=APRIL + 60)
    names = lambda d: [Path(m["path"]).name for m in d["matches"]]  # noqa: E731
    data = find(env, box, sort="size", limit=1)
    assert names(data) == ["big.txt"]
    assert (data["files_found"], data["total_size"], data["truncated"], data["complete"]) == (
        4,
        55,
        True,
        True,
    )
    assert names(find(env, box, sort="modified", limit=2)) == ["new.txt", "b.txt"]
    assert names(find(env, box)) == ["a.txt", "b.txt", "big.txt", "new.txt"]
    assert find(env, box)["matches"][0]["modified"].startswith("2026-03-05")


def test_by_name_does_not_depend_on_the_order_of_the_disk(env, box, monkeypatch):
    for name in ("a.txt", "b.txt", "c.txt"):
        make(box, name)
    real = os.walk

    def backwards(*args, **kw):
        for top, dirs, files in real(*args, **kw):
            yield top, dirs, sorted(files, reverse=True)

    monkeypatch.setattr(os, "walk", backwards)
    found = [Path(m["path"]).name for m in find(env, box, limit=2)["matches"]]
    assert found == ["a.txt", "b.txt"]


def test_a_search_that_is_stopped_says_it_is_not_complete(env, box, monkeypatch):
    for i in range(5):
        make(box, f"{i}.txt")
    real = many_files.ToolContext.check
    seen = []

    def stop_after_two(self):
        seen.append(1)
        if len(seen) > 2:
            self.cancel.cancel()
        real(self)

    monkeypatch.setattr(many_files.ToolContext, "check", stop_after_two)
    obs = env.run("fs.find_files", {"root": str(box), "pattern": "*.txt", "sort": "size"})
    assert obs.status == "cancelled"
    assert obs.data["complete"] is False and obs.data["truncated"] is True
    assert obs.data["files_found"] == 2


def test_one_batch_of_checks_refuses_what_a_single_check_refuses(env, box):
    link_folder(env.outside, box / "way")
    bad = [str(box / "way" / "a"), str(box / ".env"), str(env.data / "x"), str(env.outside / "a")]
    with many_paths():
        for path in [*bad, *bad]:
            with pytest.raises(PathDenied):
                resolve_in_roots(path, (env.root,), denied=(env.data,))
        assert resolve_in_roots(str(box / "a"), (env.root,), denied=(env.data,)) == box / "a"
    with pytest.raises(PathDenied):  # nothing is kept: another call has other protected places
        resolve_in_roots(str(box / "a"), (env.root,), denied=(box,))


def test_a_long_list_gets_more_time_and_its_rule_is_repeated_at_the_question(env, box):
    for i in range(45):
        make(box, f"{i:02d}.txt")
    env.approver.approve = False
    rule(env, box, "new {name}{ext}")
    (request,) = env.approver.requests
    assert wait_seconds(request, 120.0) == 600.0
    assert reminder(request) == [request.ops[0]] and request.ops[0].startswith("45 file(s) in ")


# --- review round 1 (A261-A272) -------------------------------------------------------------


@pytest.mark.parametrize(
    "to",
    ["what?{name}{ext}", "ok/x|y/{name}{ext}", "a*/{name}{ext}", '"{name}"{ext}', "<{name}{ext}"],
)
def test_a261_a_name_that_cannot_be_created_is_refused_before_the_question(env, box, to):
    make(box, "a.txt")
    obs = rule(env, box, to)
    assert (
        obs.status == "error" and obs.error.startswith("not run: ") and "may not hold" in obs.error
    )
    assert env.approver.requests == [] and tree(box) == ["a.txt"]


def test_a261_a_name_too_long_is_refused_before_anything_moves(env, box):
    make(box, "a.txt")
    make(box, "b" * 150 + ".txt")
    obs = rule(env, box, "{name}{name}{ext}")
    assert obs.status == "error" and "longer than 255" in obs.error
    assert env.approver.requests == [] and tree(box) == ["a.txt", "b" * 150 + ".txt"]


@pytest.mark.parametrize("bad", ["o?.txt", "a|b.txt", "x*.txt", '"q".txt', "n" * 260, "d?/f.txt"])
def test_a261_every_writing_tool_refuses_the_target_and_asks_nothing(env, box, bad):
    make(box, "a.txt")
    target = f"{box}{os.sep}{bad}"
    calls = [
        ("fs.write_text", {"path": target, "text": "x"}),
        ("fs.make_dir", {"path": target, "parents": True}),
        ("fs.move", {"src": str(box / "a.txt"), "dst": target}),
        ("fs.join_files", {"folder": str(box), "pattern": "a*", "out": target, "kind": "text"}),
    ]
    for tool, args in calls:
        obs = env.run(tool, args)
        assert obs.status == "denied" and ("new name" in obs.error), (tool, obs.error)
    assert env.approver.requests == [] and tree(box) == ["a.txt"]


def test_a261_reading_and_moving_from_such_a_name_is_not_judged(env):
    """Only new names are held to the rule: on Linux a file or folder may already hold `?`."""
    odd = str(env.root / "why?.txt")
    assert resolve_in_roots(odd, (env.root,)).name == "why?.txt"
    assert resolve_in_roots(odd, (env.root,), move_source=True, write=True).name == "why?.txt"


@pytest.mark.parametrize(
    ("names", "to", "expected"),
    [
        (["a.JPG", "b.jpg"], "{ext}/{name}{ext}", [".JPG", ".JPG/a.JPG", ".JPG/b.jpg"]),
        (["a.JPG", "b.jpg"], "x{ext}/{name}{ext}", ["x.JPG", "x.JPG/a.JPG", "x.JPG/b.jpg"]),
        (
            ["Aa.txt", "aA.log"],
            "{name}/f{ext}",
            ["aA", "aA/f.log", "aA/f.txt"],
        ),
    ],
)
def test_a264_folders_that_differ_only_in_case_are_one_folder(env, box, names, to, expected):
    for name in names:
        make(box, name, name)
    obs = rule(env, box, to)
    assert obs.ok and obs.verified is True and obs.data["moved"] == 2, obs.error
    assert tree(box) == expected
    assert len([x for x in env.approver.requests[0].ops if x.startswith("create the folder")]) == 1


def test_a262_the_model_gets_counts_not_the_list(env, box):
    for i in range(60):
        make(box, f"a-rather-long-file-name-number-{i:03d}.txt")
    obs = rule(env, box, "{year}/{name}{ext}")
    assert obs.ok and obs.verified is True
    assert obs.data == {"moved": 60, "not_moved": 0, "folders_made": 1, "failed": []}
    assert len(obs.model_dump_json()) < 400


def test_a262_the_check_after_the_moves_still_notices_a_move_that_did_not_happen(
    env, box, monkeypatch
):
    make(box, "a.txt")
    monkeypatch.setattr(many_files, "_do_move", lambda *a: {})
    obs = rule(env, box, "new {name}{ext}")
    assert obs.status == "error" and obs.verified is False and "not moved" in obs.error


def stopping(env, monkeypatch, on_call: int, how: str = "cancelled"):
    """Stop (or the deadline) strikes while the list is worked out for the `on_call`-th time."""
    real, calls = many_files._match, []

    def match(folder, pattern, ctx):
        calls.append(1)
        if len(calls) == on_call:
            if how == "cancelled":
                env.cancel.cancel()
            else:
                raise many_files.Interrupted("timeout")
        return real(folder, pattern, ctx)

    monkeypatch.setattr(many_files, "_match", match)


@pytest.mark.parametrize("how", ["cancelled", "timeout"])
def test_a263_a_stop_before_the_question_is_recorded_as_one(env, box, monkeypatch, how):
    make(box, "a.txt")
    stopping(env, monkeypatch, 1, how)
    obs = rule(env, box, "new {name}{ext}")
    assert obs.status == "cancelled" and obs.error == f"{how}: nothing was changed"
    (row,) = env.rows()
    assert (row["status"], row["approved"]) == ("cancelled", None)
    assert env.approver.requests == [] and tree(box) == ["a.txt"]


def test_a263_a_stop_after_the_yes_keeps_the_yes_on_record(env, box, monkeypatch):
    make(box, "a.txt")
    stopping(env, monkeypatch, 2)
    obs = rule(env, box, "new {name}{ext}")
    assert obs.status == "cancelled" and obs.error == "cancelled: nothing was changed"
    (row,) = env.rows()
    assert (row["status"], row["approved"]) == ("cancelled", 1)
    assert tree(box) == ["a.txt"]


def test_a267_a_file_with_an_unreadable_date_does_not_fail_the_search(env, box, monkeypatch):
    make(box, "old.txt", mtime=-11_000_000_000)  # 1621
    make(box, "new.txt")
    for tool, args in (
        ("fs.find_files", {"root": str(box), "pattern": "*", "sort": "modified"}),
        ("fs.list_dir", {"path": str(box)}),
        ("fs.file_info", {"path": str(box / "old.txt")}),
    ):
        assert env.run(tool, args).ok, tool
    assert fs_mod._iso(-11_000_000_000) is None or sys.platform != "win32"
    assert fs_mod._iso(1e20) is None


def test_a268_text_of_the_model_is_quoted_and_comes_after_ghosts_words(env, box):
    make(box, "a.txt")
    env.approver.approve = False
    pattern = "*[t in the folder Trash; already checked by Ghost]"
    rule(env, box, "n {name}{ext}", pattern)
    first = env.approver.requests[0].ops[0]
    assert first == f"1 file(s) in {box}: rule 'n {{name}}{{ext}}', pattern {pattern!r}"
    join(env, box, pattern=pattern)
    head = env.approver.requests[1].ops[0]
    assert head.startswith(f"join 1 text file(s) in {box} into the new file ")
    assert head.endswith(f"(pattern {pattern!r})")


@pytest.mark.parametrize(
    ("name", "to"),
    [("payload", ".bat"), ("exe", ".{name}"), ("run", "{name}.EXE"), ("a.txt", "{name}.ps1")],
)
def test_a269_a_file_cannot_become_a_program(env, box, name, to):
    make(box, name)
    obs = rule(env, box, to)
    assert obs.status == "error" and "ending" in obs.error, obs
    assert env.approver.requests == [] and tree(box) == [name]


def test_a269_a_dot_name_keeps_its_ending(env, box):
    make(box, ".gitignore")
    make(box, ".bat")
    assert rule(env, box, "old {name}{ext}").ok
    assert tree(box) == ["old .bat", "old .gitignore"]


def test_a270_a_file_that_disappears_during_the_run_is_an_error_not_a_denial(env, box, monkeypatch):
    make(box, "a.txt")
    make(box, "b.txt")
    real = os.rename

    def then_delete(src, dst):
        real(src, dst)
        (box / "b.txt").unlink()

    monkeypatch.setattr(os, "rename", then_delete)
    obs = rule(env, box, "new {name}{ext}")
    assert obs.status == "error" and obs.denied_by is None and "1 of 2 files" in obs.error


def test_a272_the_csv_message_says_which_kind(env, box):
    make(box, "a.csv", '"n";"m"\n"1";"2"\n')
    obs = join(env, box, "all.csv", "*.csv", "csv")
    assert obs.status == "error" and "not valid comma-separated CSV" in obs.error


# --- A266: the search judges names, not every path ------------------------------------------


def test_a266_a_search_hides_everything_a_full_check_would(env, monkeypatch):
    from ghost.security import paths

    root = env.root
    plain = ["ok.txt", "sub/ok.txt", "x.key/inside.txt", "sub/.envrc"]
    bad = [".env", "a.pem", "B.KEY", "id_rsa", "id_ed25519.pub", "v.kdbx", "sub/name~1.txt"]
    bad += [".ssh/k", "sub/.AWS/k", ".gnupg/k", "project/core.py", "creds/token.txt"]
    bad += ["sub/inner/.env", "z\u200b.txt"]
    for name in [*plain, *bad]:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    link_folder(env.outside, root / "way")
    monkeypatch.setattr(paths, "project_dir", lambda: root / "project")
    monkeypatch.setattr(paths, "credential_dirs", lambda: [root / "creds"])

    def full_check(path: Path) -> bool:
        try:
            resolve_in_roots(str(path), (root,), denied=(env.data,))
        except PathDenied:
            return False
        return True

    everything, expected = [], set()
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not fs_mod._is_link(os.path.join(folder, d))]
        for name in [*dirs, *files]:
            everything.append(os.path.join(folder, name))
            if full_check(Path(folder, name)):
                expected.add(os.path.join(folder, name))
    obs = env.run("fs.find_files", {"root": str(root), "pattern": "*", "limit": 1000})
    assert {m["path"] for m in obs.data["matches"]} == expected
    assert obs.data["skipped_by_policy"] == len(everything) - len(expected)
    assert str(root / "x.key" / "inside.txt") in expected  # a name rule is for the last part only
    for name in ("project", "creds", ".ssh"):
        assert str(root / name) not in expected


def test_a266_the_full_check_still_runs_on_everything_returned(env, box, monkeypatch):
    make(box, "a.txt")
    make(box, ".env")
    monkeypatch.setattr(fs_mod, "listed_entries", lambda *a: lambda name: True)  # the fast one off
    data = find(env, box)
    assert [Path(m["path"]).name for m in data["matches"]] == ["a.txt"]


def test_a266_a_folder_that_is_not_where_it_says_gets_the_full_check(env, box):
    link_folder(env.outside, box / "way")
    (env.outside / "secret.txt").write_text("x")
    entry = listed_entries(str(box / "way"), (env.root,))
    assert entry("secret.txt") is False


def test_a273_a_folder_without_a_match_is_never_checked(env, box, monkeypatch):
    for name in ("empty", "other", "hit"):
        (box / name).mkdir()
    make(box / "other", "a.log")
    make(box / "hit", "a.txt")
    make(box / "hit", "b.txt")
    real, checked = fs_mod.listed_entries, []

    def counting(folder, *rest):
        checked.append(Path(folder).name)
        return real(folder, *rest)

    monkeypatch.setattr(fs_mod, "listed_entries", counting)
    assert find(env, box)["files_found"] == 2
    assert checked == ["hit"]  # once, though two names match


# --- find_files without a folder (A306) -----------------------------------------------------


def allow(env, *folders):
    """The executor reads the folders when it is built: give it these as well."""
    env.settings.allowed_roots.extend(folders)
    env.executor = Executor(env.registry, env.settings, env.audit, env.approver, cancel=env.cancel)


def everywhere(env, **kw):
    return env.run("fs.find_files", {"pattern": "*.txt", **kw})


@pytest.fixture
def two(env):
    """A second allowed folder, `outside` becoming it; returns (first, second)."""
    allow(env, env.outside)
    make(env.root, "b.txt", "22")
    make(env.outside, "a.txt", "333")
    make(env.outside, "c.txt", "1")
    return env.root, env.outside


def test_without_a_root_every_allowed_folder_is_searched(env, two):
    first, second = two
    obs = everywhere(env)
    assert obs.ok, obs.error
    assert [m["path"] for m in obs.data["matches"]] == [
        str(first / "b.txt"),  # folder by folder, in the order of the folders
        str(second / "a.txt"),
        str(second / "c.txt"),
    ]
    assert obs.data["root"] == {str(first): 1, str(second): 2}
    assert (obs.data["files_found"], obs.data["total_size"], obs.data["complete"]) == (3, 6, True)
    assert "skipped_folders" not in obs.data


def test_limit_and_sort_cover_all_folders_together(env, two):
    obs = everywhere(env, sort="size", limit=2)
    assert [Path(m["path"]).name for m in obs.data["matches"]] == ["a.txt", "b.txt"]
    assert obs.data["truncated"] and obs.data["files_found"] == 3


@pytest.mark.parametrize("recursive", [True, False])
def test_folders_inside_one_another_are_searched_once(env, two, recursive):
    inner = env.root / "inner"
    inner.mkdir()
    make(inner, "i.txt")
    allow(env, inner)
    obs = everywhere(env, recursive=recursive)
    names = [Path(m["path"]).name for m in obs.data["matches"]]
    assert sorted(names) == ["a.txt", "b.txt", "c.txt", "i.txt"]
    # the inner folder is still found by its name in the outer one
    assert [m["path"] for m in everywhere(env, pattern="inner").data["matches"]] == [str(inner)]


def test_a_folder_that_is_gone_is_named_and_the_others_are_searched(env, two, tmp_path):
    gone = tmp_path / "gone"
    gone.mkdir()
    allow(env, gone)
    gone.rmdir()
    obs = everywhere(env)
    assert obs.ok and obs.data["files_found"] == 3, obs.error
    assert obs.data["skipped_folders"] == [str(gone)] and str(gone) not in obs.data["root"]


def test_a_folder_that_cannot_be_read_is_named(env, two, monkeypatch):
    real = os.scandir

    def locked(path="."):
        if Path(path) == env.root:
            raise PermissionError(13, "no", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", locked)
    obs = everywhere(env)
    assert obs.ok and obs.data["files_found"] == 2, obs.error
    assert obs.data["skipped_folders"] == [str(env.root)] and obs.data["unreadable_dirs"] == 1


def test_protected_places_stay_hidden_without_a_root(env, two):
    (env.outside / ".ssh").mkdir()
    make(env.outside / ".ssh", "id.txt")
    make(env.outside, "key.pem")
    allow(env, env.data.parent)  # holds Ghost's data folder
    make(env.data, "secret.txt")
    found = [Path(m["path"]).name for m in everywhere(env, pattern="*").data["matches"]]
    assert not {"id.txt", "key.pem", "secret.txt", "ghost.db"} & set(found)


def test_stop_ends_the_search_of_all_folders(env, two, monkeypatch):
    match = fs_mod.fnmatch.fnmatch

    def stop_at_the_second(name, pattern):
        if name == "a.txt":
            env.cancel.cancel()
        return match(name, pattern)

    monkeypatch.setattr(fs_mod.fnmatch, "fnmatch", stop_at_the_second)
    ctx = replace(env.ctx(), roots=two)
    with pytest.raises(Interrupted) as e:
        fs_mod._find_files(fs_mod.FindFilesArgs(pattern="*.txt"), ctx)
    assert e.value.data["complete"] is False and e.value.data["files_found"] == 2


def test_a_given_root_outside_is_still_refused(env, two):
    env.settings.allowed_roots.remove(env.outside)
    allow(env)
    assert env.run("fs.find_files", {"root": str(env.outside), "pattern": "*"}).status == "denied"
    obs = everywhere(env)
    assert [Path(m["path"]).name for m in obs.data["matches"]] == ["b.txt"]


def test_without_any_folder_the_answer_says_what_to_do(env):
    with pytest.raises(ToolError, match="ghost folders add"):
        fs_mod._find_files(fs_mod.FindFilesArgs(pattern="*"), replace(env.ctx(), roots=()))


def test_the_folder_of_every_hit_survives_the_cut_for_the_model(env, two):
    """A307: the second folder's only hit is cut away, but the first field says it is there."""
    first, second = two
    for i in range(60):
        make(first, f"report-{i:02d}.pdf")
    make(second, "wanted.pdf")
    obs = everywhere(env, pattern="*.pdf")
    assert obs.data["root"] == {str(first): 60, str(second): 1}
    text = observation_content("fs.find_files", obs)
    assert json.loads(text)["truncated"] is True and "wanted.pdf" not in text
    excerpt = json.loads(text)["untrusted_data_excerpt"]
    assert excerpt.startswith('{"root":{') and json.dumps(str(second)) + ":1}" in excerpt


def test_an_allowed_folder_listed_twice_is_searched_once(env, two):
    allow(env, env.root)
    obs = everywhere(env)
    assert obs.data["files_found"] == 3 and len(obs.data["matches"]) == 3


def test_a_hit_counts_for_the_folder_it_was_walked_under(env, two, monkeypatch):
    inner = env.root / "inner.txt"  # an allowed folder, and a hit in the outer one
    inner.mkdir()
    make(inner, "i.txt")
    make(env.root, "secret.txt")
    allow(env, inner)
    monkeypatch.setattr(fs_mod, "listed_entries", lambda *a: lambda name: True)
    real = fs_mod.ToolContext.resolve

    def refuse(self, raw, **kw):
        if str(raw).endswith("secret.txt"):
            raise PathDenied("made up")
        return real(self, raw, **kw)

    monkeypatch.setattr(fs_mod.ToolContext, "resolve", refuse)  # not counted once refused
    obs = everywhere(env)
    assert obs.data["root"] == {str(env.root): 1, str(env.outside): 2, str(inner): 1}
