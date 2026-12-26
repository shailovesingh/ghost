import enum
import json
import os
from typing import Literal

import pytest

from ghost.tools import default_registry, filesystem, many_files, trash
from ghost.tools.base import (
    FsPath,
    RiskTier,
    Tool,
    ToolArgs,
    ToolRegistry,
    iter_path_args,
    unmarked_path_fields,
)


def test_every_registered_path_field_is_fspath_and_r2_has_verify():
    tools = default_registry().all()
    assert {t.name for t in tools} >= {"fs.move", "fs.move_batch", "sys.info"}
    for tool in tools:
        assert unmarked_path_fields(tool.args_model) == [], tool.name
        assert tool.args_model.model_config["extra"] == "forbid", tool.name
        if tool.risk >= RiskTier.R2:
            assert tool.verify is not None and tool.describe is not None, tool.name


def test_unmarked_path_like_field_is_detected_and_rejected():
    class Bad(ToolArgs):
        target_dir: str

    assert unmarked_path_fields(Bad) == ["Bad.target_dir"]
    with pytest.raises(ValueError, match="FsPath"):
        ToolRegistry().register(Tool("x.bad", "d", Bad, RiskTier.R0, lambda a, c: {}))


def test_unmarked_nested_field_is_detected():
    class Inner(ToolArgs):
        dst: str

    class Outer(ToolArgs):
        items: list[Inner]

    assert unmarked_path_fields(Outer) == ["Inner.dst"]


def test_r2_tool_without_verify_cannot_be_built():
    class Ok(ToolArgs):
        path: FsPath.write_new

    with pytest.raises(ValueError, match="verify"):
        Tool("x.mut", "d", Ok, RiskTier.R2, lambda a, c: {})


def test_duplicate_names_refused():
    reg = ToolRegistry()
    tool = Tool("x.a", "d", ToolArgs, RiskTier.R0, lambda a, c: {})
    reg.register(tool)
    with pytest.raises(ValueError, match="duplicate"):
        reg.register(tool)


def test_schemas_are_json_serialisable():
    schemas = default_registry().schemas()
    json.dumps(schemas)
    move = next(s for s in schemas if s["name"] == "fs.move")
    assert set(move["parameters"]["properties"]) == {"src", "dst"}


def test_iter_path_args_finds_nested_locations():
    from ghost.tools.filesystem import MoveBatchArgs

    args = MoveBatchArgs.model_validate(
        {"moves": [{"src": "a", "dst": "b"}, {"src": "c", "dst": "d"}]}
    )
    assert list(iter_path_args(args)) == [
        ("moves[0].src", "move_src", "a"),
        ("moves[0].dst", "write_new", "b"),
        ("moves[1].src", "move_src", "c"),
        ("moves[1].dst", "write_new", "d"),
    ]


_PREAMBLE = """
import dataclasses, typing
from ghost.tools.base import FsPath, ToolArgs

class Item(ToolArgs):
    path: FsPath.read

class TD(typing.TypedDict):
    path: str

@dataclasses.dataclass
class DC:
    path: str

class NT(typing.NamedTuple):
    path: str

Alias = typing.TypeAliasType("Alias", list[Item]) if hasattr(typing, "TypeAliasType") else None
"""


@pytest.mark.parametrize(
    "annotation",
    [
        "tuple[Item, ...]",
        "dict[str, Item]",
        "list[FsPath.read]",
        "Item | None",
        "tuple[FsPath.read, ...]",
        "dict[str, FsPath.read]",
        "list[TD]",
        "list[DC]",
        "NT",
        "list[NT]",
        "Alias",
        "list[Alias]",
        "typing.Any",
        "dict",
        "list",
        "bytes",
        "object",
    ],
)
def test_path_shapes_the_policy_cannot_see_are_rejected(annotation):
    namespace: dict = {}
    exec(_PREAMBLE + f"class Bad(ToolArgs):\n    things: {annotation}\n", namespace)
    if "Alias" in annotation and namespace["Alias"] is None:
        pytest.skip("PEP 695 type aliases need Python 3.12")
    bad = namespace["Bad"]
    assert any("unsupported shape" in p for p in unmarked_path_fields(bad))
    with pytest.raises(ValueError, match="unsupported shape"):
        ToolRegistry().register(Tool("x.bad", "d", bad, RiskTier.R0, lambda a, c: {}))


def test_fspath_on_a_non_str_field_is_rejected():
    class Bad(ToolArgs):
        path: FsPath.read
        other: FsPath.write_new

    Bad.model_fields["other"].annotation = int  # simulate a mis-typed path argument
    assert unmarked_path_fields(Bad) == [
        "Bad.other (FsPath must be a str; a str or None only to read)"
    ]


def test_supported_shapes_register():
    class Item(ToolArgs):
        path: FsPath.read

    class Color(enum.Enum):
        RED = "red"

    class Good(ToolArgs):
        one: Item
        many: list[Item]
        names: list[str]
        count: int = 1
        ratio: float = 0.5
        flag: bool = False
        maybe: str | None = None
        mode: Literal["a", "b"] = "a"
        color: Color = Color.RED
        counts: list[int] | None = None

    assert unmarked_path_fields(Good) == []


@pytest.mark.parametrize("name", ["file", "folder", "target", "dest", "log_file"])
def test_wider_path_like_names_must_be_fspath(name):
    model = type("M", (ToolArgs,), {"__annotations__": {name: str}})
    assert unmarked_path_fields(model) == [f"M.{name}"]


# --- Phase 1b: A11, desktop markers, the every-argument approval check -----------------------


def test_args_model_must_subclass_toolargs():
    """A11: a plain BaseModel (with extra="allow") would hide extra keys from the policy."""
    from pydantic import BaseModel, ConfigDict

    class Loose(BaseModel):
        model_config = ConfigDict(extra="allow")

    with pytest.raises(ValueError, match="must subclass ToolArgs"):
        ToolRegistry().register(Tool("x.loose", "d", Loose, RiskTier.R0, lambda a, c: {}))
    with pytest.raises(ValueError, match="must subclass ToolArgs"):
        ToolRegistry().register(Tool("x.none", "d", None, RiskTier.R0, lambda a, c: {}))


@pytest.mark.parametrize(
    "name", ["window", "element", "hwnd", "handle", "src_window", "element_ref"]
)
def test_window_and_element_like_names_must_use_the_markers(name):
    model = type("M", (ToolArgs,), {"__annotations__": {name: str}})
    assert unmarked_path_fields(model) == [f"M.{name}"]
    with pytest.raises(ValueError, match="WindowRef/ElementRef"):
        ToolRegistry().register(Tool("x.bad", "d", model, RiskTier.R0, lambda a, c: {}))


def test_window_and_element_refs_register_and_are_found():
    from ghost.tools.base import ElementRef, WindowRef, iter_target_args

    class Item(ToolArgs):
        element: ElementRef.click

    class Args(ToolArgs):
        window: WindowRef.read
        other: WindowRef.focus | None = None
        items: list[Item]

    assert unmarked_path_fields(Args) == []
    args = Args(window="w:1", items=[Item(element="e:1:2")])
    assert [(loc, m.kind, m.action, v) for loc, m, v in iter_target_args(args)] == [
        ("window", "window", "read", "w:1"),
        ("items[0].element", "element", "click", "e:1:2"),
    ]
    both = Args(window="w:1", other="w:2", items=[])
    assert [loc for loc, _, _ in iter_target_args(both)] == ["window", "other"]


def test_a_marked_target_must_be_a_str():
    from ghost.tools.base import WindowRef

    class Bad(ToolArgs):
        window: WindowRef.read

    Bad.model_fields["window"].annotation = int
    assert "WindowRef/ElementRef must be a str" in unmarked_path_fields(Bad)[0]


def test_malformed_refs_fail_validation():
    from ghost.tools.desktop.tools import ClickArgs, FocusArgs

    with pytest.raises(ValueError):
        ClickArgs(element="w:1")
    with pytest.raises(ValueError):
        FocusArgs(window="e:1:2")


def test_browser_tools_are_registered_with_the_planned_tiers():
    tiers = {t.name: t.risk.name for t in default_registry().all() if t.name.startswith("browser.")}
    assert tiers == {
        "browser.open": "R2",
        "browser.follow_link": "R2",
        "browser.read": "R1",
        "browser.fill": "R2",
        "browser.click": "R3",
    }


def test_web_refs_and_urls_register_are_found_and_must_be_marked():
    from ghost.tools.base import WebRef, WebUrl, iter_web_args

    class Item(ToolArgs):
        ref: WebRef.fill
        text: str

    class Args(ToolArgs):
        url: WebUrl.open
        items: list[Item]

    assert unmarked_path_fields(Args) == []
    args = Args(url="https://a.test/", items=[Item(ref="f1e2", text="x")])
    assert [(loc, m.kind, m.action, v) for loc, m, v in iter_web_args(args)] == [
        ("url", "url", "open", "https://a.test/"),
        ("items[0].ref", "ref", "fill", "f1e2"),
    ]

    # an unmarked field with an address-like or element-like name is refused at registration
    for name in ("url", "link", "href", "ref", "site", "address"):
        bad = type("Bad", (ToolArgs,), {"__annotations__": {name: str}})
        assert unmarked_path_fields(bad) == [f"Bad.{name}"], name


def test_malformed_web_refs_and_overlong_urls_fail_validation():
    from ghost.tools.browser.tools import ClickArgs, OpenArgs

    for ref in ("12", "e", "e1 ", "e1\n", "E1", "f1", "e1;x", "e" + "1" * 8, ""):
        with pytest.raises(ValueError):
            ClickArgs(ref=ref)
    assert ClickArgs(ref="f2e7").ref == "f2e7"
    with pytest.raises(ValueError):
        OpenArgs(url="https://a.test/" + "x" * 500)
    with pytest.raises(ValueError):
        OpenArgs(url="")


def test_desktop_tools_are_registered_with_the_planned_tiers():
    tiers = {t.name: t.risk.name for t in default_registry().all() if t.name.startswith("desktop.")}
    assert tiers == {
        "desktop.screen_info": "R0",
        "desktop.list_windows": "R1",
        "desktop.ui_tree": "R1",
        "desktop.screenshot": "R1",
        "desktop.describe": "R1",
        "desktop.find": "R1",
        "desktop.focus_window": "R2",
        "desktop.invoke": "R2",
        "desktop.click": "R2",
        "desktop.set_value": "R2",
        "desktop.type_text": "R2",
    }


# For every R2+ tool: a valid base call, and variants that each change one argument. The
# approval hash covers only describe(), so every argument that changes behaviour must show.
_BASE = "w:1"
_VARIANTS: dict[str, tuple[dict, list[dict]]] = {
    "fs.make_dir": ({"path": "a", "parents": False}, [{"path": "b"}, {"parents": True}]),
    "fs.move": ({"src": "a", "dst": "b"}, [{"src": "c"}, {"dst": "c"}]),
    "fs.move_batch": (
        {"moves": [{"src": "a", "dst": "b"}]},
        [
            {"moves": [{"src": "c", "dst": "b"}]},
            {"moves": [{"src": "a", "dst": "c"}]},
            {"moves": [{"src": "a", "dst": "b"}, {"src": "c", "dst": "d"}]},
            {"moves": [{"src": "c", "dst": "d"}, {"src": "a", "dst": "b"}]},
        ],
    ),
    "fs.write_text": ({"path": "a", "text": "x"}, [{"path": "b"}, {"text": "y"}]),
    "fs.overwrite_text": ({"path": "a", "text": "x"}, [{"path": "b"}, {"text": "y"}]),
    "fs.move_by_rule": (
        {"folder": "a", "pattern": "*", "to": "{name}{ext}"},
        [{"folder": "b"}, {"pattern": "*.txt"}, {"to": "x{ext}"}],
    ),
    "fs.join_files": (
        {"folder": "a", "pattern": "*", "out": "o", "kind": "text"},
        [{"folder": "b"}, {"pattern": "*.txt"}, {"out": "p"}, {"kind": "csv"}],
    ),
    "memory.remember": ({"text": "a"}, [{"text": "b"}, {"text": "A"}]),
    "memory.forget": ({"id": 1}, [{"id": 2}, {"id": None, "all": True}]),
    "history.forget": ({"id": 1}, [{"id": 2}, {"id": None, "all": True}]),
    "browser.open": ({"url": "https://a.test/"}, [{"url": "https://b.test/"}]),
    "browser.follow_link": ({"ref": "e1"}, [{"ref": "e2"}]),
    "browser.fill": (
        {"fields": [{"ref": "e1", "text": "x"}]},
        [
            {"fields": [{"ref": "e2", "text": "x"}]},
            {"fields": [{"ref": "e1", "text": "y"}]},
            {"fields": [{"ref": "e1", "text": "x"}, {"ref": "e2", "text": "x"}]},
        ],
    ),
    "browser.click": ({"ref": "e1"}, [{"ref": "e2"}]),
    "mcp.call": (
        {"service": "github", "tool": "a", "arguments": '{"title": "x"}'},
        [{"service": "linear"}, {"tool": "b"}, {"arguments": '{"title": "x "}'}],
    ),
    "fs.trash": ({"path": "a"}, [{"path": "b"}]),
    "undo.apply": ({"task": "cli"}, [{"task": "ab12cd34"}]),
    "desktop.focus_window": ({"window": "w:1"}, [{"window": "w:2"}]),
    "desktop.invoke": ({"element": "e:1:2"}, [{"element": "e:1:3"}]),
    "desktop.click": ({"element": "e:1:2"}, [{"element": "e:1:3"}]),
    "desktop.set_value": (
        {"element": "e:1:2", "text": "hello"},
        [{"element": "e:1:3"}, {"text": "hellp"}, {"text": "hello "}, {"text": "HELLO"}],
    ),
    "desktop.type_text": (
        {"element": "e:1:2", "text": "hello"},
        [{"element": "e:1:3"}, {"text": "hellp"}, {"text": "hello "}, {"text": "hello\n"}],
    ),
}


def _paths(args):
    """What the policy would hand describe(): one distinct string per resolved argument."""
    from ghost.tools.base import iter_target_args, iter_web_args

    found = [(loc, raw) for loc, _, raw in iter_path_args(args)]
    found += [(loc, raw) for loc, _, raw in iter_target_args(args)]
    paths = {loc: f"<{raw}>" for loc, raw in found}
    if "arguments" in type(args).model_fields:  # a call to a service: what `resolve_call` gives
        paths = {
            "warning": "",
            "name": args.service,
            "host": f"{args.service}.test",
            "signin": "your saved token",
            "connection": "0a0b0c0d",
            "version": "f" * 64,
            "claim": "only reads",
            "arguments": args.arguments,
        }
    if "task" in type(args).model_fields:  # an undo: the lines `expand` wrote
        paths["plan.line[0]"] = f"undo task {args.task}"
    if "folder" in type(args).model_fields:  # a rule: what `expand` adds, one file
        paths |= {"plan.moves[0].src": "s", "plan.moves[0].dst": "d", "plan.sources[0].path": "s"}
    for loc, marker, raw in iter_web_args(args):  # the shape of a browser identity line
        paths[loc] = {
            "open": raw,
            "link": f"site: s.test\nlink text: {raw!r}\naddress: https://s.test/{raw}",
        }.get(marker.action, f"site: s.test\nfield: {raw!r}")
    return paths


def test_every_r2_tool_has_variants_for_every_argument():
    mutating = {t.name for t in default_registry().all() if t.risk >= RiskTier.R2}
    assert mutating == set(_VARIANTS), "a new R2+ tool needs entries in _VARIANTS"
    for tool in default_registry().all():
        if tool.name in _VARIANTS:
            base, variants = _VARIANTS[tool.name]
            changed = {k for v in variants for k in v}
            assert changed == set(tool.args_model.model_fields), (
                f"{tool.name}: every argument must be changed by some variant"
            )


@pytest.mark.parametrize("name", sorted(_VARIANTS))
def test_changing_any_argument_changes_the_approval_text(name, monkeypatch):
    # the prompt of a replacement reads the old file: a made-up one stands in for it
    monkeypatch.setattr(filesystem, "_old_file", lambda path: (b"old\n", os.stat(".")))
    monkeypatch.setattr(many_files, "_joined", lambda sources, kind: (b"", 0))
    monkeypatch.setattr(trash, "_checked", lambda raw, path: os.stat("."))
    tool = default_registry().get(name)
    base, variants = _VARIANTS[name]
    base_args = tool.args_model(**base)
    base_lines = tool.describe(base_args, _paths(base_args))
    assert base_lines
    for change in variants:
        args = tool.args_model(**(base | change))
        assert tool.describe(args, _paths(args)) != base_lines, f"{name}: {change} is invisible"


def test_an_optional_path_is_accepted_for_reading_only_and_the_policy_sees_it():
    """A310: a write or move target left out would be a scope nobody was shown."""

    class Reads(ToolArgs):
        root: FsPath.read | None = None

    class Writes(ToolArgs):
        dst: FsPath.write_new | None = None

    class Both(ToolArgs):
        root: FsPath.read | FsPath.write_new | None = None

    assert unmarked_path_fields(Reads) == []
    assert list(iter_path_args(Reads(root="C:/x"))) == [("root", "read", "C:/x")]
    assert unmarked_path_fields(Writes) and unmarked_path_fields(Both)
