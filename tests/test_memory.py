"""The memory store (Phase 7): what it keeps, what it refuses, and that forgetting really removes
the words from the file. No network, no model: `tmp_path` only."""

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from ghost import memory
from ghost.memory import (
    MAX_PREFERENCES,
    PREFERENCE_CHARS,
    PROMPT_CHARS,
    MemoryRefused,
    MemoryStore,
    fit_prompt,
    match_query,
)

KEY = "gsk_thisIsAMadeUpKey0123456789"


@pytest.fixture
def store(tmp_path):
    return MemoryStore(tmp_path / "data", [KEY])


def raw_bytes(store: MemoryStore) -> bytes:
    """Everything the store keeps on disk: the file and any log or journal beside it."""
    return b"".join(p.read_bytes() for p in sorted(store.path.parent.glob("memory.db*")))


def add_entry(store, task="a task", record="[1] fs.list_dir x", summary="all fine", **kw):
    kw.setdefault("task_id", "0a0a0a0a")
    kw.setdefault("status", "done")
    kw.setdefault("resumed", False)
    return store.add_history(task=task, record=record, summary=summary, **kw)


# --- preferences ----------------------------------------------------------------------------


def test_a_preference_is_stored_listed_and_forgotten(store):
    first = store.add_preference("Put PDFs in a folder named Papers.", "owner")
    second = store.add_preference("Be brief.", "agent")
    prefs, damaged = store.preferences()
    assert damaged == 0
    assert [(p.id, p.text, p.source) for p in prefs] == [
        (first.id, "Put PDFs in a folder named Papers.", "owner"),
        (second.id, "Be brief.", "agent"),
    ]
    assert store.forget_preferences(first.id).deleted == 1
    assert [p.text for p in store.preferences()[0]] == ["Be brief."]
    assert store.forget_preferences(None).deleted == 1
    assert store.preferences() == ([], 0)
    assert store.forget_preferences(None).deleted == 0  # nothing left: not an error


def test_the_limits_are_fixed_numbers():
    assert (MAX_PREFERENCES, PREFERENCE_CHARS, PROMPT_CHARS) == (30, 300, 3000)
    assert (memory.HISTORY_KEEP, memory.HISTORY_DAYS) == (500, 180)


def test_a_preference_of_300_characters_is_kept_and_301_is_refused(store):
    store.add_preference("x" * 300, "owner")
    with pytest.raises(MemoryRefused, match="301 characters"):
        store.add_preference("y" * 301, "owner")


def test_the_31st_preference_is_refused(store):
    for i in range(MAX_PREFERENCES):
        store.add_preference(f"preference number {i}", "owner")
    with pytest.raises(MemoryRefused, match="forget one first"):
        store.add_preference("one too many", "owner")
    assert store.count("preferences") == MAX_PREFERENCES


def test_a_duplicate_is_refused_whatever_the_case(store):
    store.add_preference("Use the Papers folder.", "owner")
    with pytest.raises(MemoryRefused, match="already stored"):
        store.add_preference("use the PAPERS folder.", "agent")
    with pytest.raises(MemoryRefused, match="already stored"):
        store.add_preference("  Use the Papers folder.  ", "agent")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "line one\nline two",
        "tab\there",
        "escape \x1b[31m red",
        "carriage\rreturn",
        "bidi \u202eoverride",
        "zero\u200bwidth",
        "no\u00a0break space",
        "null\x00byte",
        "line\u2028separator",
    ],
)
def test_text_that_could_hide_or_break_a_line_is_refused(store, text):
    with pytest.raises(MemoryRefused):
        store.add_preference(text, "owner")
    assert store.count("preferences") == 0


@pytest.mark.parametrize(
    "text",
    [
        "my key is gsk_abcdefgh12345678",
        "use sk-abcdefghijklmnopqrstuv for it",
        "send it with Bearer abcdefgh12345678",
        f"remember {KEY}",
        f"the key {KEY[:-1]}9 is not the key but looks like one: gsk_{KEY[4:]}9",
    ],
)
def test_text_that_looks_like_a_secret_is_refused(store, text):
    with pytest.raises(MemoryRefused, match="secret"):
        store.add_preference(text, "owner")
    assert store.count("preferences") == 0


def test_the_configured_key_is_refused_even_if_it_has_no_known_shape(tmp_path):
    odd = "correct-horse-battery-staple"
    store = MemoryStore(tmp_path, [odd])
    with pytest.raises(MemoryRefused, match="secret"):
        store.add_preference(f"remember {odd}", "owner")
    store.add_preference("remember the horse", "owner")  # ordinary text is fine


@pytest.mark.parametrize(
    "text",
    [
        "When you sort files, put PDFs in a folder named Papers.",
        "Answer in German.",
        "Never rename files that start with 2024-.",
        "Ünïcödé and 日本語 are fine.",
    ],
)
def test_ordinary_text_is_accepted(store, text):
    assert store.add_preference(text, "owner").text == text


def test_the_prompt_takes_the_newest_first_within_the_character_cap(store):
    for i in range(MAX_PREFERENCES):
        store.add_preference(f"{i:02d} " + "w" * 96, "owner")  # 99 characters each
    prefs, _ = store.preferences()
    chosen = fit_prompt(prefs)
    assert len(chosen) < len(prefs)
    assert [p.id for p in chosen] == sorted((p.id for p in chosen), reverse=True)
    assert chosen[0].id == prefs[-1].id  # the newest is in
    assert prefs[0].id not in [p.id for p in chosen]  # the oldest is left out
    assert sum(len(p.text) for p in chosen) <= PROMPT_CHARS


# --- reading back: the file is not trusted --------------------------------------------------


def edit(store, sql, params=()):
    with sqlite3.connect(store.path) as conn:
        conn.execute(sql, params)


def test_a_damaged_preference_row_is_skipped_and_counted(store):
    good = store.add_preference("a good one", "owner")
    edit(
        store,
        "INSERT INTO preferences (text, created, source) VALUES ('bad\x1b[2Jline', 'x', 'owner')",
    )
    edit(store, "INSERT INTO preferences (text, created, source) VALUES ('who?', 'x', 'root')")
    edit(
        store,
        "INSERT INTO preferences (text, created, source) VALUES (?, 'x', 'owner')",
        ("z" * 400,),
    )
    prefs, damaged = store.preferences()
    assert [p.id for p in prefs] == [good.id] and damaged == 3


def test_a_damaged_history_row_is_skipped_and_counted(store):
    add_entry(store, task="fine task")
    edit(
        store,
        "INSERT INTO history (task_id, ended, task, status, record, summary, resumed) "
        "VALUES ('t', 'x', 'edited', 'allowed-everything', '', '', 0)",
    )
    entries, damaged = store.history(10)
    assert [e.task for e in entries] == ["fine task"] and damaged == 1


# --- history --------------------------------------------------------------------------------


def test_history_keeps_the_entry_newest_first_with_its_parts_apart(store):
    add_entry(store, task="first", summary="claim one", status="failed", resumed=True)
    add_entry(store, task="second", record="[1] fs.move a b\n      ok (verified)")
    newest, older = store.history(10)[0]
    assert (newest.task, older.task) == ("second", "first")
    assert newest.record == "[1] fs.move a b\n      ok (verified)"
    assert (older.status, older.summary, older.resumed) == ("failed", "claim one", True)
    assert newest.id > older.id


def test_history_text_is_scrubbed_and_secrets_are_masked(store):
    add_entry(store, task=f"use {KEY} and a name \ud800", summary="Bearer abcdefgh12345678 here")
    (entry,), _ = store.history(1)
    assert KEY not in entry.task and "\\ud800" in entry.task
    assert "abcdefgh12345678" not in entry.summary and "***" in entry.summary
    assert KEY.encode() not in raw_bytes(store)


def test_long_fields_are_cut_to_their_caps(store):
    add_entry(store, task="t" * 5000, record="r" * 9000, summary="s" * 5000)
    (entry,), _ = store.history(1)
    assert len(entry.task) == memory.TASK_CHARS and entry.task.endswith("…")
    assert len(entry.record) == memory.RECORD_CHARS
    assert len(entry.summary) == memory.SUMMARY_CHARS


def test_history_keeps_only_the_newest_entries(store, monkeypatch):
    monkeypatch.setattr(memory, "HISTORY_KEEP", 3)
    for i in range(5):
        add_entry(store, task=f"task {i}")
    assert [e.task for e in store.history(10)[0]] == ["task 4", "task 3", "task 2"]
    assert store.count("history") == 3


def test_history_forgets_what_is_older_than_the_limit(store):
    now = datetime.now(UTC)
    add_entry(store, task="ancient", now=now - timedelta(days=memory.HISTORY_DAYS + 1))
    add_entry(store, task="recent", now=now - timedelta(days=memory.HISTORY_DAYS - 1))
    add_entry(store, task="today", now=now)  # writing prunes
    assert [e.task for e in store.history(10)[0]] == ["today", "recent"]


# --- search ---------------------------------------------------------------------------------


def test_search_finds_words_and_their_stems_newest_first(store):
    add_entry(store, task="move the March invoice to Documents")
    add_entry(store, task="list my downloads")
    add_entry(store, task="find every invoice from last year", summary="found three invoices")
    found = [e.task for e in store.search("invoices")[0]]
    assert found == ["find every invoice from last year", "move the March invoice to Documents"]
    assert [e.task for e in store.search("invoice march")[0]] == [
        "move the March invoice to Documents"
    ]
    assert store.search("receipt") == ([], 0)  # keywords only (D53): no meaning, no synonyms


def test_search_looks_in_the_record_and_the_summary_too(store):
    add_entry(store, task="tidy up", record="[1] fs.move report_final.pdf Papers", summary="done")
    add_entry(store, task="other", summary="the quarterly zeppelin was archived")
    assert [e.task for e in store.search("zeppelin")[0]] == ["other"]
    assert [e.task for e in store.search("report_final")[0]] == ["tidy up"]


def test_search_limit(store):
    for i in range(14):
        add_entry(store, task=f"invoice {i}")
    assert len(store.search("invoice", 3)[0]) == 3
    assert len(store.search("invoice", 99)[0]) == memory.SEARCH_MAX
    assert store.search("invoice", 3)[0][0].task == "invoice 13"


@pytest.mark.parametrize(
    "query",
    [
        "invoice AND",
        "invoice OR",
        "task:invoice",
        "NEAR(a b)",
        "inv*",
        "a -b",
        "'; DROP",
    ],
)
def test_search_text_is_never_query_syntax(store, query):
    add_entry(store, task="invoice AND things")
    store.search(query)  # no sqlite3.OperationalError, whatever the words look like


def test_a_search_without_a_word_is_an_error(store):
    for query in ("", "   ", "!!! ???", '"', "((("):
        with pytest.raises(ValueError, match="no words"):
            store.search(query)


def test_match_query_quotes_every_word_and_caps_their_number():
    assert match_query('say "hello" AND task:x') == '"say" "hello" "AND" "task" "x"'
    assert len(match_query(" ".join("w" * 3 for _ in range(50))).split()) == 12


# --- forgetting for good --------------------------------------------------------------------

SECRET_WORDS = (b"zebrafishquartz", b"marchmellowfrog", b"uniquemarzipanword", b"gnomeholler")


def fill(store):
    store.add_preference("zebrafishquartz is my favourite word", "owner")
    for i in range(3):
        add_entry(
            store,
            task=f"invoice marchmellowfrog number {i} jumping",
            record="[1] fs.move gnomeholler.txt",
            summary="uniquemarzipanword done",
        )


def test_the_words_are_in_the_file_before_and_gone_after_forget_all(store):
    fill(store)
    before = raw_bytes(store)
    assert all(word in before for word in SECRET_WORDS)  # the check below can fail
    store.forget_history(None)
    store.forget_preferences(None)
    after = raw_bytes(store)
    for word in SECRET_WORDS:
        assert word not in after, word
    # not even a stem or a fragment of the index
    for fragment in (b"marzipan", b"mellowfrog", b"zebrafish", b"gnomehol"):
        assert fragment not in after, fragment
    assert store.search("marchmellowfrog") == ([], 0)


def test_forgetting_one_entry_removes_its_words_and_keeps_the_others_searchable(store):
    add_entry(store, task="keep the plumbus", summary="plumbusshine")
    add_entry(store, task="delete the quuxlamp", summary="quuxlampglow")
    doomed = store.search("quuxlamp")[0][0]
    assert b"quuxlampglow" in raw_bytes(store)
    assert store.forget_history(doomed.id).deleted == 1
    assert b"quuxlamp" not in raw_bytes(store)
    assert store.search("quuxlamp") == ([], 0)
    assert [e.task for e in store.search("plumbus")[0]] == ["keep the plumbus"]  # index intact
    add_entry(store, task="a new quuxlamp arrives")  # and still writable
    assert len(store.search("quuxlamp")[0]) == 1


def test_a_forgotten_preference_is_gone_from_the_file(store):
    keep = store.add_preference("keep the narwhalflag", "owner")
    gone = store.add_preference("drop the okapistrobe", "owner")
    assert b"okapistrobe" in raw_bytes(store)
    assert store.forget_preferences(gone.id).deleted == 1
    after = raw_bytes(store)
    assert b"okapistrobe" not in after and b"narwhalflag" in after
    assert [p.id for p in store.preferences()[0]] == [keep.id]


def test_a_pruned_entry_is_gone_from_the_file_too(store, monkeypatch):
    monkeypatch.setattr(memory, "HISTORY_KEEP", 1)
    add_entry(store, task="the first one mentions wombatclock")
    assert b"wombatclock" in raw_bytes(store)
    add_entry(store, task="the second one")  # prunes the first
    assert b"wombatclock" not in raw_bytes(store)


def test_the_log_is_cut_after_a_delete(store):
    fill(store)
    keeper = sqlite3.connect(store.path)  # an open connection keeps the -wal file around
    try:
        keeper.execute("SELECT count(*) FROM history").fetchone()
        store.forget_history(None)
        wal = store.path.with_name("memory.db-wal")
        assert not wal.exists() or wal.stat().st_size == 0
        assert b"marchmellowfrog" not in raw_bytes(store)
    finally:
        keeper.close()


def test_a_delete_says_so_when_another_program_keeps_the_old_text_in_the_file(store):
    """A131: a foreign read transaction stops the checkpoint, so the old pages stay in the file."""
    store.add_preference("drop the okapistrobe", "owner")
    add_entry(store, task="find the gnomeholler", summary="done")
    store._timeout = 0.2  # do not wait the usual 5 s for the reader
    reader = sqlite3.connect(store.path)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM preferences").fetchall()
        reader.execute("SELECT * FROM history").fetchall()
        one = store.forget_preferences(None)
        two = store.forget_history(None)
        assert (one.deleted, one.file_clean) == (1, False)  # the rows are gone, the text is not
        assert (two.deleted, two.file_clean) == (1, False)
        assert store.count("preferences") == 0 and store.count("history") == 0
        stuck = raw_bytes(store)
        assert b"okapistrobe" in stuck and b"gnomeholler" in stuck  # the claim is true
    finally:
        reader.close()
    # once the other program lets go, the next delete cleans the file, and says so
    store.add_preference("drop the narwhalflag", "owner")
    again = store.forget_preferences(None)
    assert (again.deleted, again.file_clean) == (1, True)
    assert b"okapistrobe" not in raw_bytes(store) and b"narwhalflag" not in raw_bytes(store)


def test_a_delete_with_no_reader_says_the_file_is_clean_and_nothing_to_delete_is_clean(store):
    store.add_preference("one", "owner")
    assert store.forget_preferences(None) == memory.Forgotten(1, True)
    assert store.forget_preferences(None) == memory.Forgotten(0, True)


def test_a_failed_prune_does_not_make_a_saved_entry_look_unsaved(store, monkeypatch, caplog):
    def broken(now=None):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "prune", broken)
    new_id = add_entry(store, task="the entry that was saved")
    assert [e.id for e in store.history()[0]] == [new_id]  # no exception, the row is there
    assert "could not be pruned" in caplog.text


def test_the_fts5_secure_delete_option_is_set_and_the_file_is_in_wal_mode(store):
    with sqlite3.connect(store.path) as conn:
        assert conn.execute(
            "SELECT v FROM history_fts_config WHERE k = 'secure-delete'"
        ).fetchone() == (1,)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_a_sqlite_too_old_for_a_secure_delete_refuses_to_start(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 41, 2))
    with pytest.raises(sqlite3.NotSupportedError, match="GHOST_MEMORY=false"):
        MemoryStore(tmp_path)
    assert not (tmp_path / "memory.db").exists()
