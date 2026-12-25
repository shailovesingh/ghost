"""Phase 9e step 1, test B: a short-lived AppContainer that gets a document on stdin and gives text
back on stdout. NOT part of Ghost; see `docs/plans/phase-9e-spike.md`.

It uses `ghost.platform.start_in_appcontainer` and `ghost.sandbox.build_runtime`, but its own two
throwaway profiles and a runtime copy in a temporary folder (never `data/`). pypdf comes from a
folder given on the command line (`uv pip install --target <folder> pypdf`). All documents are made
here. The memory limit is set on the started box's Job from outside; Ghost would set it at start.

    uv run --no-sync python tools/spikes/reader_probe.py <folder with pypdf>
"""

from __future__ import annotations

import compileall
import ctypes
import io
import os
import re
import shutil
import socket
import statistics
import sys
import tempfile
import threading
import time
import zipfile
import zlib
from ctypes import wintypes
from pathlib import Path

from ghost import platform as gp
from ghost import sandbox

PROFILE, OTHER = "Ghost.SpikeReader", "Ghost.SpikeOther"
MEMORY = 512 << 20
TIME_LIMIT = 30.0
OUTPUT_CAP = 1 << 20  # bytes the host takes
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


# --- the host side -------------------------------------------------------------------------------


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("times", ctypes.c_int64 * 2),
        ("LimitFlags", wintypes.DWORD),
        ("working_set", ctypes.c_size_t * 2),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("classes", wintypes.DWORD * 2),
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", BasicLimits),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
]
k32.QueryInformationJobObject.argtypes = [*k32.SetInformationJobObject.argtypes, ctypes.c_void_p]


class Reader:
    def __init__(self, runtime: Path, sid: str) -> None:
        self.runtime, self.sid = runtime, sid

    def start(self, mode: str, *args: str):  # type: ignore[no-untyped-def]
        root = str(self.runtime)
        env = {
            "SYSTEMROOT": os.environ["SYSTEMROOT"],
            "LOCALAPPDATA": root,
            "TEMP": root,
            "TMP": root,
        }
        box = gp.start_in_appcontainer(
            self.runtime / "python" / "python.exe",
            ["-I", "-S", "-B", "-X", "utf8", str(self.runtime / "boot.py"), "reader_child", mode]
            + list(args),
            self.runtime,
            env,
            self.sid,
        )
        limits = ExtendedLimits()
        # kill on close, one process, process memory
        limits.basic.LimitFlags = 0x2000 | 0x8 | 0x100
        limits.basic.ActiveProcessLimit = 1
        limits.ProcessMemoryLimit = MEMORY
        if not k32.SetInformationJobObject(
            box._job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return box

    def run(
        self,
        mode: str,
        data: bytes = b"",
        *args: str,
        limit: float = TIME_LIMIT,
        cap: int = OUTPUT_CAP,
    ) -> dict:
        """One document through one box: write on a thread, read here with a cap, a timer kills."""
        begun = time.perf_counter()
        box = self.start(mode, *args)
        started = time.perf_counter() - begun
        errors = bytearray()
        sent = []
        timed_out = threading.Event()

        def write() -> None:
            try:
                box.stdin.write(data)
                box.stdin.close()
                sent.append(True)
            except (OSError, ValueError):
                sent.append(False)

        def drain() -> None:
            try:
                while chunk := box.stderr.read1(65536):
                    del errors[: max(0, len(errors) + len(chunk) - 2048)]
                    errors.extend(chunk[-2048:])
            except (OSError, ValueError):
                pass

        def expire() -> None:
            timed_out.set()
            box.kill()

        threads = [threading.Thread(target=write), threading.Thread(target=drain)]
        timer = threading.Timer(limit, expire)
        out, capped, first = bytearray(), False, None
        try:
            timer.start()
            for t in threads:
                t.start()
            while chunk := box.stdout.read1(65536):
                first = first or time.perf_counter() - begun
                out.extend(chunk)
                if len(out) > cap:
                    capped = True
                    del out[cap:]
                    box.kill()
                    break
            code = box.wait(limit + 5)
            elapsed = time.perf_counter() - begun
            info = ExtendedLimits()
            k32.QueryInformationJobObject(
                box._job, 9, ctypes.byref(info), ctypes.sizeof(info), None
            )
            for t in threads:
                t.join(5)
            stuck = any(t.is_alive() for t in threads)
        finally:
            timer.cancel()
            box.close()
        return {
            "start_ms": round(1000 * started),
            "first_ms": round(1000 * first) if first else None,
            "seconds": round(elapsed, 2),
            "exit": hex(code),
            "out": len(out),
            "capped": capped,
            "timed_out": timed_out.is_set(),
            "stdin_taken": sent[0] if sent else None,
            "peak_MB": info.PeakProcessMemoryUsed >> 20,
            "stuck_threads": stuck,
            "text": bytes(out[:200]),
            "stderr": bytes(errors[-200:]).decode("utf-8", "replace").replace("\r\n", " | "),
        }


# --- made-up documents ---------------------------------------------------------------------------


def zipped(parts: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return out.getvalue()


def word(body: str, dtd: str = "") -> bytes:
    xml = (
        f'<?xml version="1.0"?>{dtd}<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'
    )
    return zipped({"word/document.xml": xml.encode()})


def paragraph(text: str) -> str:
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def zip_bomb(megabytes: int) -> bytes:
    out = io.BytesIO()
    with (
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z,
        z.open("word/document.xml", "w", force_zip64=True) as part,
    ):
        part.write(f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>'.encode())
        for _ in range(megabytes):
            part.write(b"A" * (1 << 20))
        part.write(b"</w:t></w:r></w:p></w:body></w:document>")
    return out.getvalue()


def laughs() -> bytes:
    entities = '<!ENTITY a0 "ha ha ha ha ha ">' + "".join(
        f'<!ENTITY a{i} "{f"&a{i - 1};" * 10}">' for i in range(1, 10)
    )
    return word(paragraph("&a9;"), f"<!DOCTYPE w:document [{entities}]>")


def quadratic() -> bytes:
    dtd = f'<!DOCTYPE w:document [<!ENTITY big "{"x" * 100_000}">]>'
    return word(paragraph("&big;" * 20_000), dtd)


def workbook(sheets: int, rows: int, shared: str, cells: int = 1) -> bytes:
    row = "<row>" + '<c t="s"><v>0</v></c>' * cells + "</row>"
    sheet = f'<worksheet xmlns="{S}"><sheetData>{row * rows}</sheetData></worksheet>'.encode()
    parts = {"xl/sharedStrings.xml": f'<sst xmlns="{S}"><si><t>{shared}</t></si></sst>'.encode()}
    for i in range(sheets):
        parts[f"xl/worksheets/sheet{i + 1:05}.xml"] = sheet
    return zipped(parts)


def stream(data: bytes, extra: str = "", deflate: bool = True) -> bytes:
    if deflate:
        data, extra = zlib.compress(data, 9), extra + " /Filter /FlateDecode"
    head = f"<< /Length {len(data)}{extra} >>\nstream\n".encode()
    return head + data + b"\nendstream"


def build_pdf(objects: list[bytes], trailer: str = "") -> bytes:
    """Objects number 1.., object 1 is the catalog."""
    out, offsets = bytearray(b"%PDF-1.7\n"), []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R{trailer} >>\n".encode()
    out += f"startxref\n{xref}\n%%EOF".encode()
    return bytes(out)


FONT = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
CATALOG = b"<< /Type /Catalog /Pages 2 0 R >>"


def document(content: bytes, pages: int = 1, resources: str = "", extra: list[bytes] = []) -> bytes:  # noqa: B006
    """1 catalog, 2 pages, 3 font, 4 content, then `extra` (from 5), then the pages."""
    first = 5 + len(extra)
    kids = " ".join(f"{first + i} 0 R" for i in range(pages))
    page = (
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        f"/Resources << /Font << /F1 3 0 R >>{resources} >> >>"
    ).encode()
    tree = f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode()
    return build_pdf([CATALOG, tree, FONT, content, *extra, *[page] * pages])


def show(text: str) -> bytes:
    return f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET\n".encode()


def pdf_cases(library: Path) -> dict[str, bytes]:
    normal = document(stream(show("Notice period is three months")))
    cycle = build_pdf([CATALOG, b"<< /Type /Pages /Kids [2 0 R 2 0 R] /Count 2 >>"])
    form = stream(
        b"/X Do\n" * 20,
        " /Type /XObject /Subtype /Form /BBox [0 0 9 9] /Resources << /XObject << /X 5 0 R >> >>",
        deflate=False,
    )
    nested = build_pdf(
        [
            CATALOG,
            b"<< /Type /Pages /Kids [] /Count 0 /Z " + b"[" * 100_000 + b"]" * 100_000 + b">>",
        ]
    )
    looped = normal.replace(
        b"/Root 1 0 R", b"/Root 1 0 R /Prev " + str(normal.rindex(b"xref\n0 ")).encode()
    )
    cases = {
        "pdf normal": normal,
        "pdf 20,000 pages": document(stream(show("a page")), pages=20_000),
        "pdf pages tree loops": cycle,
        "pdf form draws itself": document(
            stream(b"/X Do\n"), resources=" /XObject << /X 5 0 R >>", extra=[form]
        ),
        "pdf nested 100,000 deep": nested,
        "pdf xref points at itself": looped,
        "pdf 600 MB flate stream": document(stream(b" " * (600 << 20))),
        "pdf 2 million text operators": document(stream(show("a") * 2_000_000)),
        "pdf damaged": b"%PDF-1.7\n" + os.urandom(100_000),
    }
    sys.path.insert(0, str(library))
    from pypdf import PdfReader, PdfWriter

    for name, password in (("pdf RC4, empty password", ""), ("pdf RC4, a password", "secret")):
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(normal)))
        writer.encrypt(password, "owner", algorithm="RC4-128")
        out = io.BytesIO()
        writer.write(out)
        cases[name] = out.getvalue()
    # AES-128 has the same password check as RC4-128; only reading the content needs AES
    aes = cases["pdf RC4, empty password"]
    at = aes.index(b"/V 2")
    aes = aes[:at] + aes[at:].replace(
        b"/V 2",
        b"/CF << /StdCF << /CFM /AESV2 /Length 16 >> >> /StmF /StdCF /StrF /StdCF /V 4",
        1,
    ).replace(b"/R 3", b"/R 4", 1)
    xref = aes.index(b"\nxref\n") + 1
    head, tail = aes[:xref], aes[xref:]
    start = tail.rindex(b"startxref\n")
    # the dictionary may not be the last object: rebuild the offsets
    offsets = [m.start() for m in re.finditer(rb"(?m)^\d+ 0 obj", head)]
    table = f"xref\n0 {len(offsets) + 1}\n0000000000 65535 f \n" + "".join(
        f"{o:010} 00000 n \n" for o in offsets
    )
    trailer = tail[tail.index(b"trailer") : start]
    cases["pdf AES, empty password"] = (
        head + table.encode() + trailer + f"startxref\n{xref}\n%%EOF".encode()
    )
    return cases


# --- the measurements ----------------------------------------------------------------------------


def say(name: str, result: dict, note: str = "") -> None:
    keys = ("seconds", "exit", "out", "peak_MB")
    line = " ".join(f"{k}={result[k]}" for k in keys)
    for k in ("capped", "timed_out", "stuck_threads"):
        if result[k]:
            line += f" {k}"
    if result["stderr"]:
        line += f" | {result['stderr'][-130:]}"
    print(f"{name:32} {line} {note}", flush=True)


def build(work: Path, library: Path) -> tuple[Path, str, str]:
    sid = gp.appcontainer_create(PROFILE)
    other = gp.appcontainer_create(OTHER)
    layout = sandbox.BoxLayout(work / "data")
    info = sandbox.build_runtime(layout, sid)
    print(f"runtime copy: {info.seconds:.1f} s, {info.megabytes:.0f} MB, {info.files} files")
    runtime = layout.runtime
    shutil.copy(Path(__file__).with_name("reader_child.py"), runtime / "src")
    begun = time.perf_counter()
    for part in library.glob("pypdf*"):
        shutil.copytree(part, runtime / "site" / part.name)
    compileall.compile_dir(runtime / "site" / "pypdf", quiet=2)
    compileall.compile_file(runtime / "src" / "reader_child.py", quiet=2)
    size = sum(f.stat().st_size for f in library.glob("pypdf*/**/*.py"))
    print(f"pypdf into the copy: {time.perf_counter() - begun:.1f} s, {size / 1e6:.1f} MB of .py")
    gp.grant_appcontainer(runtime, other, write=False)
    return runtime, sid, other


def main() -> None:
    library = Path(sys.argv[1]).resolve()
    work = Path(tempfile.mkdtemp(prefix="ghost-reader-probe-")).resolve()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    desktops = set(gp.box_desktops())
    try:
        runtime, sid, other = build(work, library)
        reader, stranger = Reader(runtime, sid), Reader(runtime, other)

        print("\n-- start-up (ms), 6 boxes each: CreateProcess returned / first byte / exit")
        for mode in ("hello", "imports", "pdf"):
            data = pdf_cases(library)["pdf normal"] if mode == "pdf" else b""
            runs = [reader.run(mode, data) for _ in range(6)]
            print(
                f"{mode:8} start {statistics.median(r['start_ms'] for r in runs):.0f}, first "
                f"{statistics.median(r['first_ms'] or 0 for r in runs):.0f}, exit "
                f"{1000 * statistics.median(r['seconds'] for r in runs):.0f} (first run "
                f"{1000 * runs[0]['seconds']:.0f}), peak {runs[-1]['peak_MB']} MB"
            )
        print(reader.run("imports")["text"].decode(errors="replace").strip())

        print("\n-- reach")
        outside = work / "secret.txt"
        outside.write_text("made-up secret")
        port = str(listener.getsockname()[1])
        profile = Path(os.environ["LOCALAPPDATA"]) / "Packages" / PROFILE.lower() / "AC"
        socket.create_connection(("127.0.0.1", int(port)), 3).close()
        print("control: the host connects to 127.0.0.1: ALLOWED")
        for name, probe in (("same profile", reader), ("other profile", stranger)):
            sleeper = reader.start("sleep")
            sleeper.stdin.close()
            time.sleep(0.5)
            pids = f"agent-like box={sleeper.pid},host={os.getpid()}"
            box = probe.start("reach", port, str(outside), str(profile), pids)
            box.stdin.close()
            text = box.stdout.read().decode(errors="replace")
            err = box.stderr.read().decode(errors="replace")
            box.close()
            sleeper.close()
            print(f"from a reader in the {name} as the other box:\n" + text + err[-400:])
        print("profile folder exists:", profile.is_dir())

        print("\n-- limits and failures (512 MB, 30 s, host takes 1 MB)")
        big = os.urandom(20 << 20)
        for name, mode, data, kw in (
            ("eat memory", "eat", b"", {}),
            ("loop for ever", "loop", big, {}),
            ("never reads stdin, short limit", "sleep-noread", big, {"limit": 3}),
            ("floods stdout, ignores stdin", "flood", big, {}),
            ("floods stderr, ignores stdin", "flood-err", big, {"limit": 3}),
            ("exits 3", "exit3", big, {}),
            ("os.abort", "abort", big, {}),
            ("segfault", "segfault", big, {}),
            ("garbage output", "garbage", big, {}),
        ):
            # "sleep-noread" is an unknown mode: the child ends at once without reading
            result = reader.run("loop" if mode == "sleep-noread" else mode, data, **kw)
            say(name, result, f"stdin_taken={result['stdin_taken']}")

        print("\n-- hostile documents (512 MB, 30 s)")
        cases: list[tuple[str, str, bytes]] = [
            ("docx normal", "docx", word(paragraph("Notice period is three months"))),
            ("docx zip bomb 1 GB, streamed", "docx", zip_bomb(1024)),
            ("docx zip bomb 1 GB, one read", "naive", zip_bomb(1024)),
            ("docx billion laughs", "docx", laughs()),
            ("docx quadratic entities", "docx", quadratic()),
            ("docx 2 million paragraphs", "docx", word(paragraph("x") * 2_000_000)),
            (
                "docx 3 million tags, one para",
                "docx",
                word("<w:p>" + "<w:r/>" * 3_000_000 + "</w:p>"),
            ),
            ("docx nested 1 million deep", "docx", word("<a>" * 1_000_000 + "</a>" * 1_000_000)),
            ("xlsx 5,000 sheets", "xlsx", workbook(5000, 2, "cell")),
            ("xlsx one big shared string", "xlsx", workbook(1, 10_000, "s" * 1_000_000)),
            ("docx not a zip", "docx", os.urandom(100_000)),
        ]
        cases += [(name, "pdf", data) for name, data in pdf_cases(library).items()]
        for name, mode, data in cases:
            say(name, reader.run(mode, data), f"input={len(data) // 1024} KB")
    finally:
        listener.close()
        for name in (PROFILE, OTHER):
            gp.appcontainer_delete(name)
        sandbox.remove_tree(work)
        time.sleep(0.5)
        left = set(gp.box_desktops()) - desktops
        packages = Path(os.environ["LOCALAPPDATA"]) / "Packages"
        print("profile folders left:", [p.name for p in packages.glob("ghost.spike*")])
        print(f"\nwork folder removed: {not work.exists()}; profiles deleted; new desktops: {left}")


if __name__ == "__main__":
    main()
