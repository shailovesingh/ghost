"""Table-driven tests for the policy engine: every rule in the order it applies."""

from dataclasses import replace

import pytest

from ghost.security.policy import Verdict, decide
from ghost.tools.base import FsPath, RiskTier, Tool, ToolArgs


class OnePath(ToolArgs):
    path: FsPath.read


class SrcOnly(ToolArgs):
    src: FsPath.move_src


class Item(ToolArgs):
    src: FsPath.move_src
    dst: FsPath.write_new


class Batch(ToolArgs):
    moves: list[Item]


def _tool(risk, model=OnePath):
    extra = {"verify": lambda *a: None, "describe": lambda *a: []} if risk >= RiskTier.R2 else {}
    return Tool(f"t.{risk.name}", "d", model, risk, lambda a, c: {}, **extra)


@pytest.mark.parametrize(
    ("risk", "verdict"),
    [
        (RiskTier.R0, Verdict.ALLOW),
        (RiskTier.R1, Verdict.ALLOW),
        (RiskTier.R2, Verdict.ASK),
        (RiskTier.R3, Verdict.ASK),
        (RiskTier.R4, Verdict.DENY),
    ],
)
def test_risk_tier_verdicts(env, risk, verdict):
    d = decide(_tool(risk), OnePath(path=str(env.root / "a.txt")), env.ctx())
    assert d.verdict is verdict


def test_unknown_tool_denied(env):
    d = decide(None, None, env.ctx())
    assert d.verdict is Verdict.DENY and "unknown" in d.reason


def test_r4_denied_before_path_checks(env):
    d = decide(_tool(RiskTier.R4), OnePath(path=str(env.root / "a")), env.ctx())
    assert d.verdict is Verdict.DENY and "R4" in d.reason


def test_path_outside_roots_denied_even_for_r0(env):
    d = decide(_tool(RiskTier.R0), OnePath(path=str(env.outside / "a")), env.ctx())
    assert d.verdict is Verdict.DENY and d.reason.startswith("path: outside")


def test_data_dir_is_denied(env):
    ctx = replace(env.ctx(), roots=(env.root.parent,))  # data dir sits inside the root
    d = decide(_tool(RiskTier.R0), OnePath(path=str(env.data / "ghost.db")), ctx)
    assert d.verdict is Verdict.DENY and "protected" in d.reason


def test_root_cannot_be_move_source_but_can_be_read(env):
    assert decide(_tool(RiskTier.R0), OnePath(path=str(env.root)), env.ctx()).verdict is (
        Verdict.ALLOW
    )
    d = decide(_tool(RiskTier.R2, SrcOnly), SrcOnly(src=str(env.root)), env.ctx())
    assert d.verdict is Verdict.DENY and "root itself" in d.reason


def test_resolved_paths_are_returned(env):
    d = decide(
        _tool(RiskTier.R2, Item), Item(src=str(env.root / "a"), dst=str(env.root / "b")), env.ctx()
    )
    assert d.paths == {"src": str(env.root / "a"), "dst": str(env.root / "b")}


def test_nested_path_is_checked_and_named(env):
    args = Batch(
        moves=[
            Item(src=str(env.root / "a"), dst=str(env.root / "b")),
            Item(src=str(env.root / "c"), dst=str(env.outside / "d")),
        ]
    )
    d = decide(_tool(RiskTier.R2, Batch), args, env.ctx())
    assert d.verdict is Verdict.DENY and d.reason.startswith("moves[1].dst:")
