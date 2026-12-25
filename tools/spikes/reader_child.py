"""The part of `reader_probe.py` that runs inside the box: `reader_child <mode> [argument]`, the
document on stdin, text on stdout. NOT part of Ghost and not the reader of the plan: just enough to
measure the box."""

from __future__ import annotations

import io
import os
import sys
import time
from pathlib import Path

OUTPUT_CAP = 1 << 20  # characters of text
XML_CAP = 64 << 20  # uncompressed bytes of one XML part
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


class Capped(io.RawIOBase):
    def __init__(self, stream, limit: int) -> None:  # type: ignore[no-untyped-def]
        self.stream, self.left = stream, limit

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        data = self.stream.read(65536 if size < 0 else size)
        self.left -= len(data)
        if self.left < 0:
            raise ValueError("a part of the document is too large")
        return data


def elements(archive, name: str):  # type: ignore[no-untyped-def]
    """The end of every element of one part, freed again afterwards."""
    from xml.etree import ElementTree

    stack = []
    with archive.open(name) as part:
        for event, element in ElementTree.iterparse(Capped(part, XML_CAP), ("start", "end")):
            if event == "start":
                stack.append(element)
                continue
            stack.pop()
            yield element
            if stack and element.tag in (W + "p", W + "tbl", S + "row", S + "si"):
                stack[-1].remove(element)


def docx(data: bytes):  # type: ignore[no-untyped-def]
    import zipfile

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for element in elements(archive, "word/document.xml"):
            if element.tag == W + "p":
                yield "".join(t.text or "" for t in element.iter(W + "t")) + "\n"


def xlsx(data: bytes):  # type: ignore[no-untyped-def]
    import zipfile

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            for element in elements(archive, "xl/sharedStrings.xml"):
                if element.tag == S + "si":
                    shared.append("".join(t.text or "" for t in element.iter(S + "t")))
        for name in sorted(n for n in archive.namelist() if n.startswith("xl/worksheets/")):
            yield f"== {name} ==\n"
            for element in elements(archive, name):
                if element.tag == S + "row":
                    cells = []
                    for cell in element.iter(S + "c"):
                        value = cell.findtext(S + "v") or ""
                        if cell.get("t") == "s":
                            value = shared[int(value)]
                        cells.append(value)
                    yield "\t".join(cells) + "\n"


def pdf(data: bytes):  # type: ignore[no-untyped-def]
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("password")
    for page in reader.pages:
        yield page.extract_text() + "\n"


def attempt(what: str, action) -> None:  # type: ignore[no-untyped-def]
    try:
        print(f"{what}: ALLOWED {action()}")
    except BaseException as e:  # noqa: BLE001 - a probe reports whatever happens
        code = getattr(e, "winerror", None) or getattr(e, "errno", None)
        print(f"{what}: refused ({type(e).__name__} {code})")


def reach(port: str, outside: str, profile_folder: str, pids: str) -> None:
    import ctypes
    import socket
    import subprocess
    from ctypes import wintypes

    def connect() -> str:
        socket.create_connection(("127.0.0.1", int(port)), 3).close()
        return ""

    attempt("connect 127.0.0.1", connect)
    attempt("read a made-up file outside", lambda: Path(outside).read_text()[:20])
    attempt("list the user profile", lambda: len(os.listdir(os.path.dirname(profile_folder))))
    attempt("write in the runtime copy", lambda: Path("probe.txt").write_text("x"))

    def keep() -> str:
        path = os.path.join(profile_folder, "left-by-reader.txt")
        with open(path, "a") as f:
            f.write("x")
        return f"size now {os.path.getsize(path)}"

    attempt("write in the profile's own folder", keep)
    attempt(
        "start cmd.exe",
        lambda: (
            subprocess.run(
                [os.environ["SYSTEMROOT"] + r"\System32\cmd.exe", "/c", "ver"], capture_output=True
            ).returncode
        ),
    )
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    for item in pids.split(","):
        name, pid = item.split("=")
        # VM_READ, VM_WRITE|VM_OPERATION
        for label, access in (("read memory", 0x10), ("write memory", 0x28)):
            handle = k32.OpenProcess(access, False, int(pid))
            answer = "ALLOWED" if handle else f"refused ({ctypes.get_last_error()})"
            print(f"open {name} to {label}: {answer}")


def main() -> None:
    mode = sys.argv[1]
    started = time.perf_counter()
    out = sys.stdout.buffer
    if mode == "hello":
        sys.stdin.buffer.read()
        out.write(b"hello")
    elif mode == "imports":
        sys.stdin.buffer.read()
        for name in ("zipfile", "xml.etree.ElementTree", "pypdf"):
            begun = time.perf_counter()
            __import__(name)
            print(f"{name} {1000 * (time.perf_counter() - begun):.0f} ms;", end=" ")
        heavy = sorted({m.split(".")[0] for m in sys.modules} & {"langgraph", "pydantic", "ghost"})
        print(f"heavy modules: {heavy}; modules: {len(sys.modules)}")
    elif mode in ("docx", "xlsx", "pdf"):
        data = sys.stdin.buffer.read()
        made = 0
        try:
            for piece in {"docx": docx, "xlsx": xlsx, "pdf": pdf}[mode](data):
                piece = piece[: OUTPUT_CAP - made]
                made += len(piece)
                out.write(piece.encode("utf-8", "replace"))
                if made >= OUTPUT_CAP:
                    break
            sys.stderr.write(f"DONE {made} chars {time.perf_counter() - started:.2f}s")
        except BaseException as e:  # noqa: BLE001
            sys.stderr.write(
                f"REFUSED {type(e).__name__}: {str(e)[:90]} after "
                f"{time.perf_counter() - started:.2f}s"
            )
            sys.exit(2)
    elif mode == "naive":  # the whole XML part in one read: what the memory limit must catch
        import zipfile

        data = sys.stdin.buffer.read()
        try:
            print(len(zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml")))
        except MemoryError:
            sys.stderr.write("REFUSED MemoryError")
            sys.exit(2)
    elif mode == "eat":  # memory in small pieces until it fails
        held = []
        try:
            while True:
                held.append(bytearray(16 << 20))
        except MemoryError:
            count = len(held)
            held.clear()
            sys.stderr.write(f"MemoryError after {count * 16} MB")
            sys.exit(2)
    elif mode == "sleep":
        sys.stdin.buffer.read()
        time.sleep(600)
    elif mode == "loop":
        while True:
            pass
    elif mode == "flood":  # never reads stdin, writes without end
        while True:
            out.write(b"A" * 65536)
    elif mode == "flood-err":
        while True:
            sys.stderr.buffer.write(b"E" * 65536)
    elif mode == "exit3":
        os._exit(3)
    elif mode == "abort":
        os.abort()
    elif mode == "segfault":
        import ctypes

        ctypes.string_at(1)
    elif mode == "garbage":
        out.write(os.urandom(4096) + b"\x1b[2J\0{not json")
    elif mode == "reach":
        sys.stdin.buffer.read()
        reach(*sys.argv[2:])


if __name__ == "__main__":
    main()
