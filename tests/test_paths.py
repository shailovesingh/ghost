"""Adversarial tests for path scope. Every allowed root lives in tmp_path."""

import os
import sys
from pathlib import Path

import pytest

from ghost.security import paths
from ghost.security.paths import PathDenied, resolve_in_roots

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only behaviour")


@pytest.fixture
def root(tmp_path) -> Path:
    r = (tmp_path / "docs").resolve()
    r.mkdir()
    return r


@pytest.fixture
def outside(tmp_path) -> Path:
    o = (tmp_path / "outside").resolve()
    o.mkdir()
    (o / "secret.txt").write_text("secret")
    return o


def denied_reason(raw: str, root: Path, **kw) -> str:
    with pytest.raises(PathDenied) as exc:
        resolve_in_roots(raw, [root], **kw)
    return exc.value.reason


def test_traversal_is_denied(root, outside):
    assert "'..'" in denied_reason(f"{root}{os.sep}..{os.sep}outside{os.sep}secret.txt", root)
    assert "outside" in denied_reason(str(outside / "secret.txt"), root)


def test_tilde_outside_roots_denied(root, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    assert "outside" in denied_reason("~/notes.txt", root)


def test_tilde_inside_root_allowed(root, monkeypatch):
    home = root / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    assert resolve_in_roots("~/notes.txt", [root]) == home / "notes.txt"


def test_prefix_twin_is_not_inside(root, tmp_path):
    twin = tmp_path / "docs-evil"
    twin.mkdir()
    assert "outside" in denied_reason(str(twin / "a.txt"), root)


def test_symlink_escape_denied(root, outside):
    link = root / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    assert "outside" in denied_reason(str(link / "secret.txt"), root)


@windows_only
def test_junction_escape_denied(root, outside):
    import _winapi

    junction = root / "junc"
    _winapi.CreateJunction(str(outside), str(junction))
    assert "outside" in denied_reason(str(junction / "secret.txt"), root)
    assert "outside" in denied_reason(str(junction), root)


@pytest.mark.parametrize("suffix", ["a.txt:hidden", "a.txt::$DATA", "dir:x/b.txt"])
def test_alternate_data_streams_denied(root, suffix):
    assert "':'" in denied_reason(f"{root}{os.sep}{suffix}", root)


@pytest.mark.parametrize(
    "name", ["CON", "nul.txt", "COM1.log", "con .txt", "Aux", "lpt9", "CONIN$"]
)
def test_reserved_names_denied(root, name):
    assert "reserved" in denied_reason(f"{root}{os.sep}{name}", root)


@pytest.mark.parametrize(
    "raw",
    [
        r"\\server\share\x",
        "//server/share/x",
        r"\\?\C:\x",
        r"\\.\PhysicalDrive0",
        r"\/server/share",
        "/\\server",
    ],
)
def test_unc_and_device_paths_denied(root, raw):
    assert "UNC" in denied_reason(raw, root)


@pytest.mark.parametrize("name", ["PROGRA~1", "a~1.txt"])
def test_short_names_denied(root, name):
    assert "8.3" in denied_reason(f"{root}{os.sep}{name}", root)


@pytest.mark.parametrize("name", ["secret.", "secret "])
def test_trailing_dot_or_space_denied(root, name):
    assert "dot or space" in denied_reason(f"{root}{os.sep}{name}", root)


@pytest.mark.parametrize("raw", ["", "   ", "a\0b"])
def test_empty_and_nul_denied(root, raw):
    denied_reason(raw, root)


@pytest.mark.parametrize("raw", ["docs/a.txt", "a.txt", "C:a.txt", "./a.txt"])
def test_relative_paths_denied(root, raw):
    denied_reason(raw, root)


def test_project_dir_is_real_and_protected(root, monkeypatch):
    assert (paths.project_dir() / "pyproject.toml").is_file()
    monkeypatch.setattr(paths, "project_dir", lambda: root / "proj")
    assert "protected" in denied_reason(str(root / "proj" / "x.py"), root)
    assert "protected" in denied_reason(str(root / "proj"), root)


def test_data_dir_inside_root_protected(root):
    data = root / "data"
    assert "protected" in denied_reason(str(data / "ghost.db"), root, denied=[data])
    # a sibling with the same prefix is not protected
    assert resolve_in_roots(str(root / "data2" / "x"), [root], denied=[data])


@pytest.mark.parametrize(
    "rel",
    [".ssh/id_x", ".aws/credentials", "x/.gnupg/k", ".env"],
)
def test_credential_names_denied(root, rel):
    assert denied_reason(str(root / rel), root)


@pytest.mark.parametrize(
    "name", ["id_rsa", "id_rsa.pub", "id_ed25519", "cert.pem", "tls.KEY", "vault.kdbx"]
)
def test_secret_file_patterns_denied(root, name):
    assert "secret" in denied_reason(str(root / name), root)


def test_secret_lookalikes_allowed(root):
    for name in [".env.example", "notes.txt", "keyboard.txt", "idea.txt"]:
        resolve_in_roots(str(root / name), [root])


def test_credential_locations_denied(root, monkeypatch):
    monkeypatch.setenv("HOME", str(root / "home"))
    monkeypatch.setenv("USERPROFILE", str(root / "home"))
    monkeypatch.setenv("APPDATA", str(root / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(root / "Local"))
    for rel in [
        "home/.config/gh/hosts.yml",
        "Roaming/Microsoft/Credentials/x",
        "Roaming/Microsoft/Protect/x",
        "Local/Microsoft/Credentials/x",
        "Local/Google/Chrome/User Data/Default/Login Data",
        "Local/Microsoft/Edge/User Data/x",
        "Roaming/Mozilla/Firefox/Profiles/p/logins.json",
    ]:
        assert "protected" in denied_reason(str(root / rel), root), rel


def test_case_variant_of_root_allowed_on_windows(root):
    if sys.platform != "win32":
        pytest.skip("case-insensitive file systems only")
    assert resolve_in_roots(str(root).swapcase() + "\\new.txt", [root]) == root / "new.txt"


def test_nonexistent_path_inside_root_allowed(root):
    p = root / "a" / "b" / "new.txt"
    assert resolve_in_roots(str(p), [root]) == p


def test_root_itself_allowed_for_reading_but_not_as_move_source(root):
    assert resolve_in_roots(str(root), [root]) == root
    assert "root itself" in denied_reason(str(root), root, move_source=True)


def test_must_exist_and_no_existence_leak(root, outside):
    assert "does not exist" in denied_reason(str(root / "nope.txt"), root, must_exist=True)
    # outside the roots the answer is the same whether or not the file exists
    real = denied_reason(str(outside / "secret.txt"), root, must_exist=True)
    fake = denied_reason(str(outside / "nope.txt"), root, must_exist=True)
    assert real == fake and "outside" in real


def test_no_roots_configured_denies_everything(root):
    with pytest.raises(PathDenied, match="no allowed roots"):
        resolve_in_roots(str(root / "a"), [])


# --- review round 1 -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    ["\x1b[1A", "\r", "\n", "\t", "\x7f", "\x85", "\u202e", "\u200b", "\u2028", "\ud800"],
)
def test_control_and_invisible_characters_denied(root, bad):
    assert "control or invisible" in denied_reason(f"{root}{os.sep}a{bad}b", root)


def test_ordinary_unicode_names_are_still_allowed(root):
    resolve_in_roots(str(root / "résumé 日本語.txt"), [root])


def _fake_machine(root, monkeypatch):
    """Point home and app-data folders inside `root` so credential locations are testable."""
    for var, rel in [
        ("HOME", "home"),
        ("USERPROFILE", "home"),
        ("APPDATA", "home/AppData/Roaming"),
        ("LOCALAPPDATA", "home/AppData/Local"),
    ]:
        monkeypatch.setenv(var, str(root / rel))


@pytest.mark.parametrize(
    "ancestor",
    [
        "home/AppData/Local/Google",  # holds Chrome\User Data
        "home/AppData/Local",
        "home/AppData/Roaming/Microsoft",  # holds Credentials and Protect
        "home/AppData/Roaming/Mozilla",
        "home/.config",  # holds gh
        "home/AppData",
    ],
)
def test_moving_an_ancestor_of_a_credential_location_is_denied(root, monkeypatch, ancestor):
    _fake_machine(root, monkeypatch)
    target = root / ancestor
    # reading the ancestor is fine; relocating it would carry the protected folder away
    assert resolve_in_roots(str(target), [root]) == target
    assert "contains a protected location" in denied_reason(str(target), root, move_source=True)


def test_moving_an_ancestor_of_the_data_dir_is_denied(root):
    data = root / "work" / "data"
    reason = denied_reason(str(root / "work"), root, denied=[data], move_source=True)
    assert "contains a protected location" in reason
    # a sibling and a prefix twin are unaffected
    for ok in ("work2", "work/other", "work/data2"):
        assert resolve_in_roots(str(root / ok), [root], denied=[data], move_source=True)


def test_moving_an_ancestor_of_the_project_dir_is_denied(root, monkeypatch):
    monkeypatch.setattr(paths, "project_dir", lambda: root / "dev" / "ghost")
    assert "contains a protected location" in denied_reason(
        str(root / "dev"), root, move_source=True
    )
    assert resolve_in_roots(str(root / "dev2"), [root], move_source=True)


def test_ancestor_rule_does_not_apply_to_reads(root, monkeypatch):
    monkeypatch.setattr(paths, "project_dir", lambda: root / "dev" / "ghost")
    assert resolve_in_roots(str(root / "dev"), [root]) == root / "dev"
