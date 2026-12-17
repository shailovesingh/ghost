import json
import logging
import sys

from ghost.log import JsonFormatter, redact


def _record(msg, extra=None, exc_info=None):
    record = logging.makeLogRecord({"name": "ghost.test", "levelname": "INFO", "msg": msg})
    record.exc_info = exc_info
    for k, v in (extra or {}).items():
        setattr(record, k, v)
    return record


def test_json_line_with_extra_fields():
    line = JsonFormatter().format(_record("moved file", {"tool": "fs.move", "count": 3}))
    entry = json.loads(line)
    assert entry["msg"] == "moved file"
    assert entry["tool"] == "fs.move"
    assert entry["count"] == 3
    assert {"ts", "level", "logger"} <= entry.keys()


def test_secrets_are_redacted_everywhere():
    fmt = JsonFormatter(secrets=["my-literal-secret"])
    record = _record(
        "key=gsk_abcdefghij1234 and my-literal-secret",
        {"auth": "Bearer abc.def.ghi123"},
    )
    line = fmt.format(record)
    json.loads(line)  # still valid JSON
    for leaked in ("gsk_abcdefghij1234", "my-literal-secret", "abc.def.ghi123"):
        assert leaked not in line
    assert "Bearer ***" in line


def test_exception_traceback_included():
    try:
        raise ValueError("boom")
    except ValueError:
        line = JsonFormatter().format(_record("failed", exc_info=sys.exc_info()))
    assert "ValueError: boom" in json.loads(line)["exc"]


def test_redact_leaves_normal_text_alone():
    assert redact("move report.pdf to Documents") == "move report.pdf to Documents"
