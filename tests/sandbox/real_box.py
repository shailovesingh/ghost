"""The fixture for the real-box tests (`-m sandbox`, Windows): one throwaway profile and one runtime
copy for the whole session (building the copy takes about 25 s), a folder of the test's own for
everything that is written. Nothing here touches the real `Ghost.AgentBox` profile or `data/`."""

import secrets
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from ghost import platform as ghost_platform
from ghost import sandbox

HERE = Path(__file__).parent


@dataclass(frozen=True)
class SharedRuntime(sandbox.BoxLayout):
    """A layout with a data folder of its own (so a test's audit log and tasks are its own) and the
    session's runtime copy (so it is built once)."""

    shared: Path = Path()

    @property
    def runtime(self) -> Path:
        return self.shared


@dataclass
class RealBox:
    name: str
    sid: str
    runtime: Path

    def layout(self, data_dir: Path) -> sandbox.BoxLayout:
        return SharedRuntime(data_dir, self.runtime)


def _mapped_names() -> set[str]:
    """The monikers of every AppContainer profile of this user (HKCU), to see that ours is gone."""
    import winreg

    path = (
        r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion"
        r"\AppContainer\Mappings"
    )
    names: set[str] = set()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(key, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(key, sub) as item:
                        names.add(str(winreg.QueryValueEx(item, "Moniker")[0]))
                except OSError:
                    continue
    except OSError:
        pass
    return names


@pytest.fixture(scope="session", name="real_box")
def _real_box_fixture(tmp_path_factory):
    if sys.platform != "win32":
        pytest.skip("the box is a Windows AppContainer")
    name = f"ghost-test-{secrets.token_hex(4)}"
    sid = ghost_platform.appcontainer_create(name)
    base = sandbox.BoxLayout(tmp_path_factory.mktemp("box-session") / "data")
    try:
        sandbox.build_runtime(base, sid)
        shutil.copy(HERE / "box_probe.py", base.runtime / "src" / "box_probe.py")
        shutil.copy(HERE / "gonogo_child.py", base.runtime / "src" / "gonogo_child.py")
        shutil.copy(HERE / "desktop_probe.py", base.runtime / "src" / "desktop_probe.py")
        yield RealBox(name, sid, base.runtime)
    finally:
        ghost_platform.appcontainer_delete(name)
    # nothing of the profile is left behind
    local = Path.home() / "AppData" / "Local" / "Packages" / name
    assert not local.exists(), f"{local} is still there"
    assert name not in _mapped_names(), "the profile is still mapped in the registry"
