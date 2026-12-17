import enum
import json
from typing import Literal

import pytest

from ghost.tools import default_registry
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
    assert unmarked_path_fields(Bad) == ["Bad.other (FsPath must be a plain str)"]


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
