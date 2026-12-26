"""Made-up PDF, Word and Excel files, and the reader run as a plain subprocess (no container)."""

from __future__ import annotations

import io
import subprocess
import sys
import zipfile
import zlib

from ghost import documents

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def plain_reader(data: bytes, kind: str, check) -> tuple[str, bool]:
    process = subprocess.Popen(
        [sys.executable, "-I", "-m", "ghost.reader", kind],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return documents.take(process, data, check)


def zipped(parts: dict[str, str | bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return out.getvalue()


def p(text: str) -> str:
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def docx(body: str, dtd: str = "", extra: dict[str, str | bytes] | None = None) -> bytes:
    xml = (
        f'<?xml version="1.0"?>{dtd}<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'
    )
    return zipped({"word/document.xml": xml, **(extra or {})})


def xlsx(
    sheets: dict[str, str],
    shared: list[str] = [],  # noqa: B006
    styles: str = "",
    props: str = "",
) -> bytes:
    """`sheets`: name -> the XML of its rows."""
    workbook = [f'<workbook xmlns="{S}" xmlns:r="{R}">{props}<sheets>']
    rels = ['<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">']
    parts: dict[str, str | bytes] = {}
    for i, (name, rows) in enumerate(sheets.items(), 1):
        workbook.append(f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"/>')
        rels.append(f'<Relationship Id="rId{i}" Type="x" Target="worksheets/sheet{i}.xml"/>')
        parts[f"xl/worksheets/sheet{i}.xml"] = (
            f'<worksheet xmlns="{S}"><sheetData>{rows}</sheetData></worksheet>'
        )
    parts["xl/workbook.xml"] = "".join([*workbook, "</sheets></workbook>"])
    parts["xl/_rels/workbook.xml.rels"] = "".join([*rels, "</Relationships>"])
    items = "".join(f"<si><t>{t}</t></si>" for t in shared)
    parts["xl/sharedStrings.xml"] = f'<sst xmlns="{S}">{items}</sst>'
    if styles:
        parts["xl/styles.xml"] = f'<styleSheet xmlns="{S}">{styles}</styleSheet>'
    return zipped(parts)


def pdf(pages: list[str], prefix: bytes = b"") -> bytes:
    """A small PDF with one line of text on each page ("" for a page without text)."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    kids = []
    for text in pages:
        content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET\n".encode() if text else b"0 0 1 1 re f\n"
        packed = zlib.compress(content)
        objects.append(
            f"<< /Length {len(packed)} /Filter /FlateDecode >>\nstream\n".encode()
            + packed
            + b"\nendstream"
        )
        stream = len(objects)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {stream} 0 R "
            "/Resources << /Font << /F1 3 0 R >> >> >>".encode()
        )
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()
    out, offsets = bytearray(b"%PDF-1.7\n" + prefix), []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return bytes(out)


def encrypted_pdf(password: str) -> bytes:
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf(["a secret line"]))))
    writer.encrypt(password, "owner", algorithm="RC4-128")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def aes_pdf() -> bytes:
    """An AES-128 PDF with an empty password, made without `cryptography`: the password check is
    the same as RC4-128's, so an RC4 file is relabelled (only reading the content needs AES)."""
    import re

    raw = encrypted_pdf("")
    at = raw.index(b"/V 2")
    crypt = b"/CF << /StdCF << /CFM /AESV2 /Length 16 >> >> /StmF /StdCF /StrF /StdCF /V 4"
    raw = raw[:at] + raw[at:].replace(b"/V 2", crypt, 1).replace(b"/R 3", b"/R 4", 1)
    xref = raw.index(b"\nxref\n") + 1
    head = raw[:xref]
    offsets = [m.start() for m in re.finditer(rb"(?m)^\d+ 0 obj", head)]
    table = f"xref\n0 {len(offsets) + 1}\n0000000000 65535 f \n" + "".join(
        f"{o:010} 00000 n \n" for o in offsets
    )
    trailer = raw[raw.index(b"trailer", xref) : raw.rindex(b"startxref")]
    return head + table.encode() + trailer + f"startxref\n{xref}\n%%EOF".encode()
