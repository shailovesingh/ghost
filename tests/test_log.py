import json
import logging
import sys

import pytest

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


def test_scrub_writes_lone_surrogates_out_and_keeps_different_ones_different():
    from ghost.log import scrub

    assert scrub("bad\ud800.txt") == "bad\\ud800.txt"
    assert scrub("bad\ud800.txt") != scrub("bad\ud801.txt")
    assert scrub("a\udc80b\udfffc") == "a\\udc80b\\udfffc"
    assert (
        scrub("plain \u00e9 \u6587 \U0001f600") == "plain \u00e9 \u6587 \U0001f600"
    )  # not touched
    scrub("x\ud800").encode("utf-8")  # encodable


@pytest.mark.parametrize(
    "text",
    [
        "https://learn.microsoft.com/en-us/azure/virtual-machines/disk-encryption-overview",
        "risk-management-framework and task-automation-platform",
        "how does bearer authentication work",
        "Bearer Authentication explained",
    ],
)
def test_ordinary_words_are_no_keys(text):  # A209
    assert redact(text) == text


@pytest.mark.parametrize(
    "before", ["", " ", "=", '"', "(", "_", "key:\\n", "\\t", "\\u00e9", "a%3D", "%20"]
)
def test_a_key_is_found_after_an_escape_too(before):  # A209: a log line is JSON
    for key in ("sk-abcdefghij0123456789", "ghp_" + "a1" * 18):
        assert key not in redact(before + key)
    line = JsonFormatter().format(_record("got\nsk-abcdefghij0123456789"))
    assert "abcdefghij" not in line


def test_a_known_secret_is_masked_whatever_it_looks_like():
    assert redact("Bearer onlyletters", ["onlyletters"]) == "Bearer ***"


@pytest.mark.parametrize("token", ["abcdEfghIjklmnop", "ab+cd/ef==~GH", "abc/def+ghi1"])
def test_a_bearer_token_without_a_digit_is_masked(token):  # A220
    assert redact(f"Bearer {token}") == "Bearer ***"


@pytest.mark.parametrize("before", ["\\x1b", "=3D", "=0A"])
def test_a_key_after_an_escape_character_or_mail_coding_is_masked(before):  # A220
    key = "sk-abcdefghij0123456789"
    assert key not in redact(before + key)
    assert key not in JsonFormatter().format(_record(before + key))
