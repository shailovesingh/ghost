"""Reading PDF, Word and Excel files (9e, D80): the extractors as a plain subprocess (the box is
covered in `tests/sandbox/`), the host's limits and `fs.read_text`."""

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
from conftest import make_env
from doc_support import aes_pdf, docx, encrypted_pdf, p, pdf, plain_reader, xlsx, zipped

from ghost import documents, reader
from ghost.agent.messages import observation_content
from ghost.tools import filesystem
from ghost.tools.base import Interrupted, ToolError


def read(data: bytes, kind: str) -> str:
    return plain_reader(data, kind, lambda: None)[0]


def refused(data: bytes, kind: str) -> str:
    with pytest.raises(ToolError) as e:
        read(data, kind)
    return str(e.value)


# --- the extractors -------------------------------------------------------------------------


def quadratic() -> bytes:
    """One large entity used many times: about 2 GB if it were expanded."""
    dtd = '<!DOCTYPE d [<!ENTITY big "' + "x" * 100_000 + '">]>'
    return docx(p("&big;" * 20_000), dtd)


def test_word_paragraphs_and_tables_in_order_and_macros_ignored():
    cell = lambda *t: f"<w:tc>{''.join(p(x) for x in t)}</w:tc>"  # noqa: E731
    table = f"<w:tbl><w:tr>{cell('a')}{cell('b', 'c')}</w:tr><w:tr>{cell('d')}</w:tr></w:tbl>"
    body = p("first") + table + p("x</w:t><w:tab/><w:t>y")
    data = docx(body, extra={"word/vbaProject.bin": b"\x00macro"})
    assert read(data, "docx") == "first\na\tb c\nd\nx\ty\n"


def test_excel_sheets_rows_stored_results_and_dates():
    rows = (
        '<row><c r="A1" t="s"><v>0</v></c><c r="C1" t="inlineStr"><is><t>inline</t></is></c></row>'
        '<row><c r="A2"><f>1+1</f><v>2</v></c><c r="B2" t="str"><f>x</f><v>text</v></c>'
        '<c r="C2" t="b"><v>1</v></c></row>'
        '<row><c r="A3" s="1"><v>45292</v></c><c r="B3" s="2"><v>45292.5</v></c>'
        '<c r="C3" s="0"><v>45292</v></c><c r="D3" s="3"><v>0.25</v></c></row>'
    )
    styles = (
        '<numFmts><numFmt numFmtId="164" formatCode="dd/mm/yyyy hh:mm"/>'
        '<numFmt numFmtId="165" formatCode="&quot;days &quot;0.00"/></numFmts>'
        '<cellStyleXfs><xf numFmtId="14"/></cellStyleXfs>'
        '<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="164"/>'
        '<xf numFmtId="20"/></cellXfs>'
    )
    data = xlsx({"One": rows, "Two": '<row><c r="A1"><v>7</v></c></row>'}, ["hello"], styles)
    assert read(data, "xlsx") == (
        "== Sheet: One ==\nhello\t\tinline\n2\ttext\tTRUE\n"
        "2024-01-01\t2024-01-01 12:00:00\t45292\t06:00:00\n== Sheet: Two ==\n7\n"
    )
    late = xlsx({"S": '<row><c r="A1" s="1"><v>0</v></c><c r="B1" s="1"><v>2</v></c></row>'}, [],
                styles, '<workbookPr date1904="1"/>')  # fmt: skip
    assert read(late, "xlsx") == "== Sheet: S ==\n00:00:00\t1904-01-03\n"


def test_pdf_text_page_by_page():
    assert read(pdf(["Notice period: three months", "", "Second"]), "pdf") == (
        "[page 1]\nNotice period: three months\n[page 3]\nSecond\n"
    )


def test_a_pdf_without_text_and_an_empty_word_file_give_nothing():
    assert read(pdf(["", ""]), "pdf") == ""
    assert read(docx(""), "docx") == ""


@pytest.mark.parametrize(
    ("data", "kind", "words"),
    [
        (encrypted_pdf("secret"), "pdf", "password"),
        (aes_pdf(), "pdf", "encrypted"),
        (b"%PDF-1.7\n" + os.urandom(5000), "pdf", "damaged"),
        (b"PK\x03\x04" + os.urandom(5000), "docx", "damaged"),
        (xlsx({"a": ""}), "docx", "not what the file's ending says"),
        (docx(p("x")), "xlsx", "not what the file's ending says"),
        (quadratic(), "docx", "damaged"),
    ],
    ids=["password", "aes", "bad pdf", "bad zip", "xlsx as docx", "docx as xlsx", "entity"],
)
def test_refusals_have_their_own_words(data, kind, words):
    assert words in refused(data, kind)


def test_an_rc4_pdf_with_an_empty_password_is_read():
    assert "a secret line" in read(encrypted_pdf(""), "pdf")


def test_a_zip_bomb_and_entity_bomb_are_stopped():
    bomb = docx("<w:p><w:r><w:t>" + "A" * (reader.PART_CAP + 1000) + "</w:t></w:r></w:p>")
    assert len(bomb) < 1 << 20
    assert "too large" in refused(bomb, "docx")
    entities = '<!ENTITY a0 "ha ha ha ha ha ">' + "".join(
        f'<!ENTITY a{i} "{f"&a{i - 1};" * 10}">' for i in range(1, 10)
    )
    assert "damaged" in refused(docx(p("&a9;"), f"<!DOCTYPE d [{entities}]>"), "docx")


def test_thousands_of_sheets_and_a_text_over_the_cap():
    row = '<row><c r="A1" t="s"><v>0</v></c></row>'
    assert read(xlsx({f"s{i}": row for i in range(2000)}, ["v"]), "xlsx").count("== Sheet") == 2000
    text, complete = plain_reader(xlsx({"s": row * 3000}, ["é" * 1000]), "xlsx", lambda: None)
    assert not complete and len(text.encode()) <= reader.TEXT_CAP
    assert text.endswith("é") and len(text) > 500_000


# --- the host's limits ----------------------------------------------------------------------


def child(code: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


BIG = b"x" * (8 << 20)


def test_a_reader_that_never_ends_is_ended(monkeypatch):
    monkeypatch.setattr(documents, "TIME_LIMIT_S", 1.0)
    with pytest.raises(ToolError, match="took longer"):
        documents.take(child("import time; time.sleep(60)"), BIG, lambda: None)


def test_stop_ends_the_reader_at_once():
    def check() -> None:
        raise Interrupted("cancelled")

    with pytest.raises(Interrupted):
        documents.take(child("import time; time.sleep(60)"), BIG, check)


def test_a_reader_that_floods_is_cut_and_one_that_lies_is_refused():
    flood = "import sys\nwhile True: sys.stderr.write('e'*9999); sys.stdout.write('o'*9999)"
    text, complete = documents.take(child(flood), BIG, lambda: None)
    assert not complete and len(text) == reader.TEXT_CAP
    with pytest.raises(ToolError, match="damaged"):
        documents.take(child("import sys; sys.stdout.buffer.write(b'\\xff')"), b"", lambda: None)
    with pytest.raises(ToolError, match="damaged"):
        documents.take(child("import os; os.abort()"), b"", lambda: None)


# --- fs.read_text ---------------------------------------------------------------------------


@pytest.fixture
def docs(tmp_path):
    return make_env(tmp_path, reader=plain_reader)


def run(env, name: str, data: bytes, **args):
    path = env.root / name
    path.write_bytes(data)
    return env.run("fs.read_text", {"path": str(path), **args})


def test_the_tool_reads_each_kind(docs):
    for name, data, kind in (
        ("c.pdf", pdf(["three months"]), "PDF"),
        ("c.docx", docx(p("three months")), "Word"),
        ("c.XLSX", xlsx({"a": '<row><c t="str"><v>three months</v></c></row>'}), "Excel"),
    ):
        obs = run(docs, name, data)
        assert obs.ok and "three months" in obs.data["text"] and obs.data["document"] == kind, obs
        assert obs.data["next_start"] is None and not obs.data["total_is_at_least"]


@pytest.mark.parametrize(
    ("name", "data", "words"),
    [
        ("a.pdf", docx(p("x")), "ending"),
        ("a.docx", pdf(["x"]), "ending"),
        ("a.txt", pdf(["x"]), "does not end in .pdf"),
        ("a.pdf", b"just text", "ending"),
        ("a.doc", b"\xd0\xcf\x11\xe0" + b"\0" * 100, "old .doc"),
        ("a.docx", b"\xd0\xcf\x11\xe0" + b"\0" * 100, "password"),
        ("a.zip", zipped({"x": "y"}), "binary"),
        ("a.pdf", pdf([""]), "scan"),
        ("a.docx", docx(""), "holds no text"),
    ],
)
def test_the_tool_refuses_and_says_why(docs, name, data, words):
    obs = run(docs, name, data)
    assert not obs.ok and words in obs.error, obs


def test_too_large_a_document_is_not_sent_to_the_reader(docs, monkeypatch):
    monkeypatch.setattr(documents, "MAX_DOCUMENT_BYTES", 100)
    obs = run(docs, "a.pdf", pdf(["x"]))
    assert not obs.ok and "larger than" in obs.error


def parts(env, name: str, data: bytes) -> str:
    out, start = [], 0
    while start is not None:
        obs = run(env, name, data, start=start)
        assert obs.ok, obs
        sent = observation_content("fs__read_text", obs)
        assert '"truncated":true' not in sent  # the model sees the whole part
        out.append(obs.data["text"])
        assert obs.data["start"] == start
        start = obs.data["next_start"]
    assert len("".join(out)) == obs.data["total_chars"]
    return "".join(out)


def test_parts_join_to_exactly_the_text(docs):
    text = "".join(f'{i} "quoted" \\ é中\t\x01\r\n' for i in range(2000))
    assert parts(docs, "long.txt", text.encode()) == text
    body = "".join(p(f"clause {i} &quot;x&quot;") for i in range(1500))
    whole = read(docx(body), "docx")
    assert parts(docs, "long.docx", docx(body)) == whole


def test_start_past_the_end_and_today_s_plain_reading(docs):
    obs = run(docs, "a.txt", b"hello", start=5)
    assert not obs.ok and "5 characters" in obs.error
    assert run(docs, "e.txt", b"", start=0).data["text"] == ""
    obs = run(docs, "a.txt", b"hello", max_bytes=3)
    assert obs.data == {
        "path": str(docs.root / "a.txt"),
        "text": "hel",
        "bytes_read": 3,
        "size": 5,
        "truncated": True,
    }


def test_the_question_names_the_kind_of_document(docs):
    (docs.root / "c.pdf").write_bytes(pdf(["x"]))
    args = {"path": str(docs.root / "c.pdf"), "start": 10}
    docs.executor.agent_tools = frozenset({"fs.read_text"})
    docs.executor.execute("fs.read_text", args, caller="agent")
    (request,) = docs.approver.requests
    assert request.ops[0] == f"read the text of the PDF document {args['path']}, from character 10"


def test_without_the_box_nothing_is_parsed(tmp_path):
    env = make_env(tmp_path)  # conftest: GHOST_SANDBOX=false
    obs = run(env, "c.pdf", pdf(["x"]))
    assert not obs.ok and ("off" in obs.error or "Windows only" in obs.error)
    assert env.run("fs.read_text", {"path": str(env.root / "c.pdf")}).error == obs.error


def test_the_host_does_not_import_the_parsers():
    code = (
        "import sys, ghost.documents, ghost.__main__, ghost.tools.filesystem as f;"
        "print([m for m in sys.modules if m.split('.')[0] in ('pypdf', 'zipfile_')])"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_every_minute_of_a_day_is_that_minute():  # A285
    epoch = datetime(1899, 12, 30)
    for minute in range(24 * 60):
        want = f"{minute // 60:02}:{minute % 60:02}:00"
        assert reader._date(repr(minute / 1440), epoch) == want
        assert reader._date(repr(45292 + minute / 1440), epoch).endswith(
            want if minute else "2024-01-01"
        )


def test_excel_durations_are_not_dates():  # A285
    cells = "".join(f'<c r="{c}1" s="{i}"><v>1.25</v></c>' for i, c in enumerate("ABCD", 1))
    styles = (
        '<numFmts><numFmt numFmtId="164" formatCode="[h]:mm"/>'
        '<numFmt numFmtId="165" formatCode="[mm]:ss"/>'
        '<numFmt numFmtId="166" formatCode="[Red]h:mm"/></numFmts>'
        '<cellXfs><xf numFmtId="0"/><xf numFmtId="164"/><xf numFmtId="165"/>'
        '<xf numFmtId="46"/><xf numFmtId="166"/></cellXfs>'
    )
    text = read(xlsx({"S": f"<row>{cells}</row>"}, [], styles), "xlsx")
    assert text == "== Sheet: S ==\n30:00:00\t30:00:00\t30:00:00\t1899-12-31 06:00:00\n"


STRICT = "http://purl.oclc.org/ooxml/"


@pytest.mark.parametrize(
    ("kind", "data"),
    [
        ("docx", zipped({"word/document.xml": f'<w:document xmlns:w="{STRICT}w"/>'})),
        (
            "xlsx",
            zipped(
                {
                    "xl/workbook.xml": f'<workbook xmlns="{STRICT}s"/>',
                    "xl/_rels/workbook.xml.rels": "<Relationships/>",
                }
            ),
        ),
    ],
)
def test_a_strict_open_xml_file_is_not_called_empty(kind, data):  # A297
    with pytest.raises(ToolError, match="Strict Open XML"):
        read(data, kind)


@pytest.mark.parametrize("text", ["\x1b" * 6000, '"' * 6000, "\x1b[31mERR\x1b[0m\x07" * 900])
def test_a_part_is_never_empty(text):  # A294
    part = filesystem._part(Path("C:/x/a.txt"), text, 0, 65536, True)
    assert 500 < len(part["text"]) == part["next_start"]
    assert len(json.dumps(part["text"])) <= filesystem._PART_JSON
