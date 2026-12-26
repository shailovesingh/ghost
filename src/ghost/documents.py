"""The host's side of reading a PDF, Word or Excel document (9e, D80).

The host opens the file (the tool does, with the usual checks), sends the bytes to a **reader box**
(`ghost/reader.py` in an AppContainer of its own, no capability, 512 MB, 30 s) and takes back at
most 1 MB of text. It never parses the document itself: without the box nothing is read.
The reader box holds no part of a task, no key and no path.
"""

from __future__ import annotations

import codecs
import os
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ghost import reader, sandbox
from ghost.tools.base import ToolError

TIME_LIMIT_S = 30.0
MEMORY_LIMIT = 512 << 20
MAX_DOCUMENT_BYTES = 20 << 20

# the ending of a document -> what the reader is told it is
KINDS = {".pdf": "pdf", ".docx": "docx", ".xlsx": "xlsx"}
KIND_NAMES = {"pdf": "PDF", "docx": "Word", "xlsx": "Excel"}
_OLD_ENDINGS = (".doc", ".xls")
_MAGIC = {"pdf": b"%PDF-", "docx": b"PK\x03\x04", "xlsx": b"PK\x03\x04"}
_OLE = b"\xd0\xcf\x11\xe0"  # old Office files, and Office files with a password

_WHY = {
    reader.PASSWORD: "the document is protected with a password: Ghost cannot read it",
    reader.ENCRYPTED: "the document is encrypted and Ghost cannot read this kind of encryption",
    reader.TOO_LARGE: "the document is too large or too complex to read",
    reader.MISMATCH: "the content is not what the file's ending says: refused",
    reader.OTHER_FORM: (
        "this Word or Excel file is saved in a form Ghost cannot read (such as Strict Open "
        "XML): save it as an ordinary .docx or .xlsx"
    ),
}
_DAMAGED = "the document could not be read: it is damaged, or not what its ending says"

# (data, kind, check) -> (text, complete). `check` raises to stop (Stop, the tool's deadline).
Reader = Callable[[bytes, str, Callable[[], None]], tuple[str, bool]]


def check_content(path: Path, raw: bytes) -> str | None:
    """What kind of document `raw` is, by its content and ending together. None: not a document,
    read it as text. `ToolError`: it is one, but not one that can be read."""
    ending = path.suffix.lower()
    if ending in _OLD_ENDINGS and raw.startswith(_OLE):
        raise ToolError(f"old {ending} files cannot be read: save it as {ending}x or PDF")
    kind = KINDS.get(ending)
    if kind is None:
        if raw.startswith(b"%PDF-"):
            raise ToolError("this is a PDF, but its name does not end in .pdf: refused")
        return None
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise ToolError(f"the document is larger than {MAX_DOCUMENT_BYTES >> 20} MB")
    if kind != "pdf" and raw.startswith(_OLE):
        raise ToolError(_WHY[reader.PASSWORD])
    if not raw.startswith(_MAGIC[kind]):
        raise ToolError(_WHY[reader.MISMATCH])
    return kind


def take(process: Any, data: bytes, check: Callable[[], None]) -> tuple[str, bool]:
    """One document through one started reader (a `BoxProcess`, or a plain subprocess in tests):
    write on a thread, drain the errors on a thread, count the text while reading it and end the
    process at the limits. Returns (text, complete). The process is ended and closed here."""
    stopped: list[BaseException] = []
    done = threading.Event()
    late = threading.Event()

    def write() -> None:
        try:
            process.stdin.write(data)
            process.stdin.close()
        except (OSError, ValueError):
            pass  # it ended, or was ended, before it took everything

    def drain() -> None:  # what a parser warns about is the document's to choose: thrown away
        try:
            while process.stderr.read(65536):
                pass
        except (OSError, ValueError):
            pass

    def watch() -> None:
        deadline = time.monotonic() + TIME_LIMIT_S
        while not done.wait(0.05):
            try:
                check()
            except BaseException as e:  # Stop or the deadline: said again by the caller's thread
                stopped.append(e)
            if stopped or time.monotonic() > deadline:
                late.set()
                process.kill()
                return

    threads = [threading.Thread(target=f, daemon=True) for f in (write, drain, watch)]
    out = bytearray()
    complete = True
    try:
        for thread in threads:
            thread.start()
        while chunk := process.stdout.read(65536):
            out += chunk
            if len(out) > reader.TEXT_CAP:
                complete = False
                del out[reader.TEXT_CAP :]
                process.kill()
                break
        try:
            code = process.wait(TIME_LIMIT_S)
        except subprocess.TimeoutExpired:
            late.set()
            code = None
    finally:
        done.set()
        process.kill()
        for thread in threads:
            if thread.ident is not None:
                thread.join(5)
        if hasattr(process, "close"):
            process.close()
        else:  # a subprocess (tests)
            process.wait(5)
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
    if stopped:
        raise stopped[0]
    if complete:
        if late.is_set():
            raise ToolError(f"reading the document took longer than {TIME_LIMIT_S:.0f} seconds")
        if code != 0:
            raise ToolError(_WHY.get(code, _DAMAGED))
    try:
        # a cut may go through a character: that last piece is left out
        text = codecs.getincrementaldecoder("utf-8")().decode(bytes(out), final=complete)
    except UnicodeDecodeError:
        raise ToolError(_DAMAGED) from None
    return text, complete


def box_reader(data_dir: Path, enabled: bool) -> Reader:
    """The reader of the real box. Where there is no box, it says why and reads nothing."""

    def read(data: bytes, kind: str, check: Callable[[], None]) -> tuple[str, bool]:
        if not sandbox.available():
            raise ToolError(
                "documents are read only inside Ghost's locked box, which exists on Windows only"
            )
        if not enabled:
            raise ToolError(
                "documents are read only inside Ghost's locked box, which is off "
                "(GHOST_SANDBOX=false)"
            )
        try:
            layout, _, _ = sandbox.prepare(data_dir)
            runtime = str(layout.runtime)
            environment = {
                "SYSTEMROOT": os.environ.get("SYSTEMROOT") or "C:\\Windows",
                "TEMP": runtime,
                "TMP": runtime,
                "LOCALAPPDATA": runtime,
            }
            process = sandbox.start_reader(layout, kind, environment, MEMORY_LIMIT)
        except sandbox.SandboxError as e:
            raise ToolError(f"the document was not read: {e}") from e
        return take(process, data, check)

    return read
