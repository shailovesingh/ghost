"""The page's source and its build (decision D49): plain-text rendering only, only the four
packages, a pinned lockfile, a committed build that is the build of this source."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "ui"
STATIC = ROOT / "src" / "ghost" / "api" / "static"

# Ways untrusted text could become markup or code. The page never needs any of them: React escapes
# what it renders as text, and the page's CSP would block inline script anyway.
FORBIDDEN = {
    "dangerouslySetInnerHTML": r"dangerouslySetInnerHTML",
    "innerHTML": r"\binnerHTML\b",
    "outerHTML": r"\bouterHTML\b",
    "insertAdjacentHTML": r"insertAdjacent(HTML|Element)",
    "document.write": r"document\s*\.\s*write",
    "eval": r"\beval\s*\(",
    "Function constructor": r"\bnew\s+Function\b|\bFunction\s*\(",
    "string timer": r"set(Timeout|Interval)\s*\(\s*[\"'`]",
    "srcdoc": r"\bsrcdoc\b",
    "javascript: address": r"javascript:",
    "a Markdown or HTML library": r"from\s+[\"'](marked|markdown|react-markdown|remark|rehype|"
    r"dompurify|sanitize-html|showdown|snarkdown)",
    "inline style (blocked by the CSP)": r"\bstyle\s*=\s*\{",
    "storage for the token": r"\b(localStorage|sessionStorage|indexedDB)\b|document\s*\.\s*cookie",
    "a request other than the WebSocket": r"\b(fetch|XMLHttpRequest|sendBeacon|EventSource)\b",
    "opening other pages": r"window\s*\.\s*open\s*\(|location\s*\.\s*(href|assign|replace)\s*=",
    "dynamic import": r"\bimport\s*\(",
}


def sources() -> list[Path]:
    """The page's own source, and the demo website's entry around it (D75)."""
    return [
        p
        for folder in ("src", "demo")
        for p in (UI / folder).rglob("*")
        if p.suffix in {".ts", ".tsx", ".css"}
    ]


def problems(text: str) -> list[str]:
    return [name for name, pattern in FORBIDDEN.items() if re.search(pattern, text)]


def test_the_checker_finds_each_forbidden_thing():
    samples = {
        "dangerouslySetInnerHTML": "<div dangerouslySetInnerHTML={{__html: x}} />",
        "innerHTML": "el.innerHTML = x",
        "outerHTML": "el.outerHTML = x",
        "insertAdjacentHTML": "el.insertAdjacentHTML('beforeend', x)",
        "document.write": "document.write(x)",
        "eval": "eval(x)",
        "Function constructor": "new Function('return 1')",
        "string timer": "setTimeout('alert(1)', 5)",
        "srcdoc": "<iframe srcdoc={x} />",
        "javascript: address": "<a href='javascript:alert(1)'>",
        "a Markdown or HTML library": "import { marked } from 'marked'",
        "inline style (blocked by the CSP)": "<div style={{color: 'red'}} />",
        "storage for the token": "localStorage.setItem('t', token)",
        "a request other than the WebSocket": "fetch('/api/status')",
        "opening other pages": "window.open(url)",
        "dynamic import": "import('./x')",
    }
    assert set(samples) == set(FORBIDDEN)
    for name, text in samples.items():
        assert name in problems(text), name
    assert problems("setTimeout(() => x(), 5); const el = <p>{text}</p>;") == []


def test_the_page_source_has_none_of_the_forbidden_things():
    files = sources()
    assert len(files) >= 5
    found = {str(p.relative_to(UI)): problems(p.read_text("utf-8")) for p in files}
    assert {k: v for k, v in found.items() if v} == {}


def test_the_page_imports_only_react():
    # "virtual:recordings" is the demo's own recordings, put together by its build
    allowed = {"react", "react-dom/client", "react/jsx-runtime", "virtual:recordings"}
    for p in sources():
        if p.suffix == ".css":
            continue
        for m in re.finditer(r"""from\s+["']([^"']+)["']""", p.read_text("utf-8")):
            name = m.group(1)
            assert name.startswith(".") or name in allowed, (p.name, name)


def test_the_token_is_read_removed_from_the_address_and_kept_in_memory():
    main = (UI / "src" / "main.tsx").read_text("utf-8")
    assert "location.hash" in main and "replaceState" in main
    app = (UI / "src" / "useGhost.ts").read_text("utf-8")
    assert "hello" in app and "ws://${window.location.host}/ws" in app


def test_only_the_planned_packages_are_asked_for():
    pkg = json.loads((UI / "package.json").read_text("utf-8"))
    assert set(pkg["dependencies"]) == {"react", "react-dom"}
    # the build tools, and the types the compiler needs for react (no Vite plugin was needed)
    assert set(pkg["devDependencies"]) == {"typescript", "vite", "@types/react", "@types/react-dom"}
    for version in (*pkg["dependencies"].values(), *pkg["devDependencies"].values()):
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), version  # exact: no ranges
    assert "scripts" in pkg and not {"preinstall", "install", "postinstall", "prepare"} & set(
        pkg["scripts"]
    )


def test_the_lockfile_pins_every_package_to_the_npm_registry_with_a_hash():
    lock = json.loads((UI / "package-lock.json").read_text("utf-8"))
    assert lock["lockfileVersion"] >= 3
    packages = {k: v for k, v in lock["packages"].items() if k}
    assert len(packages) >= 20
    for name, p in packages.items():
        assert p["resolved"].startswith("https://registry.npmjs.org/"), name
        assert p["integrity"].startswith("sha512-"), name
    assert not [n for n, p in packages.items() if p.get("link")]


def test_the_committed_page_has_no_inline_script_handler_or_style():
    html = (STATIC / "index.html").read_text("utf-8")
    assert re.findall(r"<script\b[^>]*>", html), "the page has a script"
    for tag in re.findall(r"<script\b[^>]*>", html):
        assert 'src="/assets/' in tag and 'type="module"' in tag
    for body in re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S):
        assert body.strip() == ""  # no inline script
    assert not re.search(r"\son[a-z]+\s*=", html) and "style=" not in html and "<style" not in html
    assert sorted(p.name for p in STATIC.iterdir()) == ["assets", "index.html"]
    assert sorted(p.suffix for p in (STATIC / "assets").iterdir()) == [".css", ".js"]
    js = next((STATIC / "assets").glob("*.js")).read_text("utf-8")
    assert not re.search(r"\beval\s*\(|new\s+Function\b", js)


def test_the_attributes_say_what_git_does_to_the_page_and_its_build():
    attributes = (ROOT / ".gitattributes").read_text("utf-8")
    assert "src/ghost/api/static/** -text" in attributes  # the build: not one byte changed
    assert "ui/** text eol=lf" in attributes  # the source: LF in every checkout (A123)


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_a_windows_checkout_gets_the_source_in_lf_and_the_build_unchanged(tmp_path):
    """The real rules, in a scratch repository with `core.autocrlf=true` (a default Windows git).

    Vite copies `ui/index.html` into the build with its line endings, so a CRLF copy builds a
    different `static/index.html` and the build-match test fails in a fresh checkout (A123)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args: str) -> None:
        done = subprocess.run(
            ["git", *args], cwd=repo, env=env, capture_output=True, text=True, timeout=60
        )
        assert done.returncode == 0, done.stderr

    git("init", "-q")
    git("config", "core.autocrlf", "true")
    (repo / ".gitattributes").write_bytes((ROOT / ".gitattributes").read_bytes())
    files = {
        "ui/index.html": b"<html>\n<body>\n</body>\n</html>\n",
        "ui/src/App.tsx": b"export const a = 1;\nexport const b = 2;\n",
        "src/ghost/api/static/index.html": b"<html>\n<body></body>\n</html>\n",
    }
    for name, data in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
    git("add", "-A")
    for name in files:
        (repo / name).unlink()
    git("checkout-index", "-a")
    for name, data in files.items():
        assert (repo / name).read_bytes() == data, name  # LF, as stored: no CRLF came back

    # a CRLF copy of the source (an editor, or an older checkout) is stored as LF again
    (repo / "ui/index.html").write_bytes(files["ui/index.html"].replace(b"\n", b"\r\n"))
    git("add", "ui/index.html")
    (repo / "ui/index.html").unlink()
    git("checkout-index", "ui/index.html")
    assert (repo / "ui/index.html").read_bytes() == files["ui/index.html"]


def _build(out: Path) -> subprocess.CompletedProcess:
    npm = shutil.which("npm")
    return subprocess.run(
        [npm, "run", "build", "--", "--outDir", str(out), "--emptyOutDir"],
        cwd=UI,
        capture_output=True,
        text=True,
        timeout=300,
    )


@pytest.mark.skipif(
    shutil.which("npm") is None or not (UI / "node_modules").is_dir(),
    reason="needs Node and the page's installed packages (cd ui; npm ci --ignore-scripts)",
)
def test_the_committed_page_is_the_build_of_this_source(tmp_path):
    out = tmp_path / "fresh"
    done = _build(out)
    assert done.returncode == 0, done.stdout + done.stderr

    def tree(base: Path) -> dict[str, bytes]:
        return {str(p.relative_to(base)): p.read_bytes() for p in base.rglob("*") if p.is_file()}

    assert tree(out) == tree(STATIC), (
        "src/ghost/api/static is not the build of ui/: run `cd ui && npm ci --ignore-scripts "
        "&& npm run build` and commit the result"
    )
