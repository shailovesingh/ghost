"""Turns one PDF, Word or Excel document into plain text, inside the reader box (9e, D80).

`python -m ghost.reader <pdf|docx|xlsx>`: the document on stdin, UTF-8 text on stdout, and the exit
code says why there is no text. It runs in an AppContainer of its own with no capability, so a
document that attacks this program reaches nothing. **The host never imports the parsers**: it
only starts this module (`ghost/documents.py`) and treats what comes back as untrusted.

Only the stdlib and `pypdf`, and nothing of Ghost's: this module is what a hostile file meets.
"""

from __future__ import annotations

import io
import posixpath
import re
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import IO

# The exit codes (the host has a sentence for each; anything else counts as damaged)
PASSWORD, ENCRYPTED, DAMAGED, TOO_LARGE, MISMATCH = 10, 11, 12, 13, 14
OTHER_FORM = 15  # an Office file whose XML is in namespaces this module does not know

TEXT_CAP = 1 << 20  # bytes of text the host takes; this module writes a little more, to say so
PART_CAP = 64 << 20  # uncompressed bytes of one XML part

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"


class Refused(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


class _Capped(io.RawIOBase):
    """A part of the zip that stops at `PART_CAP`, whatever its header claims."""

    def __init__(self, stream: IO[bytes]) -> None:
        self._stream, self._left = stream, PART_CAP

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        data = self._stream.read(65536 if size < 0 else size)
        self._left -= len(data)
        if self._left < 0:
            raise Refused(TOO_LARGE)
        return data


def _events(archive, name: str, drop: tuple[str, ...] = (), root: str = ""):  # type: ignore[no-untyped-def]
    """("start" | "end", element) of one part, as a stream. An element with a tag in `drop` is
    taken out of its parent after its end, so a long part does not stay in memory."""
    from xml.etree import ElementTree

    stack = []
    with archive.open(name) as part:
        for event, element in ElementTree.iterparse(_Capped(part), ("start", "end")):
            if event == "start":
                # A297: unknown namespaces would read as an empty document
                if root and not stack and element.tag != root:
                    raise Refused(OTHER_FORM)
                stack.append(element)
                yield event, element
                continue
            stack.pop()
            yield event, element
            if stack and element.tag in drop:
                stack[-1].remove(element)


def _paragraph(element) -> str:  # type: ignore[no-untyped-def]
    out = []
    for node in element.iter():
        if node.tag == _W + "t":
            out.append(node.text or "")
        elif node.tag == _W + "tab":
            out.append("\t")
        elif node.tag in (_W + "br", _W + "cr"):
            out.append("\n")
    return "".join(out)


def _docx(archive) -> Iterator[str]:  # type: ignore[no-untyped-def]
    """Paragraphs and tables in the order of the body; a table row is a line, cells by tabs.
    Headers, footers, footnotes and comments are not read."""
    rows: list[list[list[str]]] = []  # one per open table row: its cells, each a list of texts
    skipped = 0
    drop = (_W + "p", _W + "tr", _W + "tbl")
    for event, element in _events(archive, "word/document.xml", drop, _W + "document"):
        tag = element.tag
        if tag == _FALLBACK:  # the same content again, for old programs
            skipped += 1 if event == "start" else -1
        elif skipped:
            continue
        elif event == "start":
            if tag == _W + "tr":
                rows.append([])
            elif tag == _W + "tc" and rows:
                rows[-1].append([])
        elif tag == _W + "p":
            text = _paragraph(element)
            element.clear()
            if rows and rows[-1]:
                rows[-1][-1].append(text)
            else:
                yield text + "\n"
        elif tag == _W + "tr" and rows:
            line = "\t".join(" ".join(cell) for cell in rows.pop())
            if rows and rows[-1]:  # a table inside a cell
                rows[-1][-1].append(line)
            else:
                yield line + "\n"


def _is_date_format(code: str) -> bool:
    plain = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", code)
    return bool(re.search(r"[dmyhs]", plain, re.IGNORECASE))


def _is_duration(code: str) -> bool:
    """`[h]`, `[m]`, `[s]`: elapsed time, which goes past 24 hours."""
    return bool(re.search(r"\[(h+|m+|s+)\]", re.sub(r'"[^"]*"|\\.', "", code), re.IGNORECASE))


def _date_styles(archive) -> dict[int, bool]:  # type: ignore[no-untyped-def]
    """The style numbers of cells whose number is a date or a time -> is it a duration."""
    if "xl/styles.xml" not in archive.namelist():
        return {}
    custom: dict[str, str] = {}
    formats: list[str] = []
    inside = False
    for event, element in _events(archive, "xl/styles.xml"):
        if element.tag == _S + "cellXfs":
            inside = event == "start"
        elif event == "end" and element.tag == _S + "numFmt":
            custom[element.get("numFmtId", "")] = element.get("formatCode", "")
        elif event == "end" and element.tag == _S + "xf" and inside:
            formats.append(element.get("numFmtId", "0"))
    built_in = {str(n) for n in (*range(14, 23), 45, 46, 47)}
    styles = {}
    for i, number in enumerate(formats):
        if number not in custom:
            if number in built_in:
                styles[i] = number == "46"  # [h]:mm:ss
        elif _is_duration(custom[number]):
            styles[i] = True
        elif _is_date_format(custom[number]):
            styles[i] = False
    return styles


def _date(value: str, epoch: datetime, duration: bool = False) -> str:
    try:
        # to whole seconds: a minute stored as a fraction of a day is a hair short (A285)
        seconds = round(float(value) * 86_400)
        moment = epoch + timedelta(seconds=seconds)
    except (ValueError, OverflowError):
        return value
    if duration and seconds >= 0:
        return f"{seconds // 3600}:{seconds % 3600 // 60:02}:{seconds % 60:02}"
    if 0 <= float(value) < 1:
        return moment.strftime("%H:%M:%S")
    return moment.strftime("%Y-%m-%d" if seconds % 86_400 == 0 else "%Y-%m-%d %H:%M:%S")


def _column(reference: str) -> int:
    """0 for A1, 26 for AA7; -1 if there is no usable reference."""
    letters = re.match(r"[A-Z]{1,3}", reference)
    if not letters:
        return -1
    number = 0
    for letter in letters[0]:
        number = number * 26 + ord(letter) - ord("A") + 1
    return number - 1


def _string(element) -> str:  # type: ignore[no-untyped-def]
    """The text of a shared or inline string; phonetic hints are left out."""
    hints = {id(t) for hint in element.iter(_S + "rPh") for t in hint.iter(_S + "t")}
    return "".join(t.text or "" for t in element.iter(_S + "t") if id(t) not in hints)


def _sheets(archive) -> tuple[list[tuple[str, str]], datetime]:  # type: ignore[no-untyped-def]
    """(name, part) of every sheet in the workbook's order, and where its dates count from."""
    targets = {}
    for event, element in _events(archive, "xl/_rels/workbook.xml.rels"):
        if event == "end" and element.tag.endswith("}Relationship"):
            target = element.get("Target", "")
            part = target.lstrip("/") if target.startswith("/") else "xl/" + target
            targets[element.get("Id")] = posixpath.normpath(part)
    sheets, epoch = [], datetime(1899, 12, 30)
    for event, element in _events(archive, "xl/workbook.xml", root=_S + "workbook"):
        if event != "end":
            continue
        if element.tag == _S + "workbookPr" and element.get("date1904") in ("1", "true"):
            epoch = datetime(1904, 1, 1)
        elif element.tag == _S + "sheet" and (part := targets.get(element.get(_R + "id"))):
            sheets.append((element.get("name", ""), part))
    return sheets, epoch


def _xlsx(archive) -> Iterator[str]:  # type: ignore[no-untyped-def]
    """Every sheet with its name, rows as lines. A formula gives its stored result."""
    names = set(archive.namelist())
    shared: list[str] = []
    if "xl/sharedStrings.xml" in names:
        for event, element in _events(archive, "xl/sharedStrings.xml", (_S + "si",)):
            if event == "end" and element.tag == _S + "si":
                shared.append(_string(element))
    dates = _date_styles(archive)
    sheets, epoch = _sheets(archive)
    for name, part in sheets:
        if part not in names:
            continue
        yield f"== Sheet: {name} ==\n"
        for event, element in _events(archive, part, (_S + "row",), _S + "worksheet"):
            if event != "end" or element.tag != _S + "row":
                continue
            line: list[str] = []
            for cell in element.iter(_S + "c"):
                kind = cell.get("t", "n")
                value = cell.findtext(_S + "v") or ""
                if kind == "s" and value:
                    value = shared[int(value)]
                elif kind == "inlineStr":
                    value = _string(cell)
                elif kind == "b" and value:
                    value = "TRUE" if value == "1" else "FALSE"
                elif kind == "n" and value and int(cell.get("s", "0")) in dates:
                    value = _date(value, epoch, dates[int(cell.get("s", "0"))])
                if value:
                    # keep columns apart; a far-away cell does not buy thousands of tabs
                    gap = min(_column(cell.get("r", "")) - len(line), 50)
                    line += [""] * max(gap, 0)
                    line.append(value)
            if line:
                yield "\t".join(line) + "\n"


def _office(kind: str, data: bytes) -> Iterator[str]:
    import zipfile

    main = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml"}[kind]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if main not in archive.namelist():
            raise Refused(MISMATCH)
        yield from (_docx if kind == "docx" else _xlsx)(archive)


def _pdf(data: bytes) -> Iterator[str]:
    from pypdf import PdfReader
    from pypdf.errors import DependencyError, LimitReachedError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise Refused(PASSWORD)
        for number, page in enumerate(reader.pages, 1):
            if (text := page.extract_text()).strip():
                yield f"[page {number}]\n{text}\n"
    except DependencyError:  # AES needs `cryptography`, which Ghost does not have (A280)
        raise Refused(ENCRYPTED) from None
    except LimitReachedError:
        raise Refused(TOO_LARGE) from None


def extract(kind: str, data: bytes) -> Iterator[str]:
    """The text in pieces. Raises `Refused`, or whatever the parser raises for a damaged file."""
    return _pdf(data) if kind == "pdf" else _office(kind, data)


def main() -> int:
    kind = sys.argv[1]
    data = sys.stdin.buffer.read()
    left = TEXT_CAP + 16  # more than the host takes: it sees that there was more
    try:
        for piece in extract(kind, data):
            encoded = piece.encode("utf-8", "replace")[:left]
            sys.stdout.buffer.write(encoded)
            left -= len(encoded)
            if left <= 0:
                break
    except Refused as e:
        return e.code
    except MemoryError:
        return TOO_LARGE
    except Exception:
        return DAMAGED
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
