"""When a schedule is due (D85, D87), with a made-up clock, and the checks of its file."""

import json
import os
from datetime import datetime, timedelta

import pytest

from ghost import schedules

MONDAY = datetime(2026, 12, 28, 8, 0)


def make(kind="daily", time="09:00", day="", weekday=0, now=MONDAY):
    return schedules.new("list my folder", kind, time, day, weekday, now)


def at(day: int, hour: int = 9, minute: int = 0) -> datetime:
    return datetime(2026, 12, 28, hour, minute) + timedelta(days=day)


@pytest.mark.parametrize(
    "s, runs",
    [
        (make("daily"), [0, 1, 2, 3, 4, 5, 6, 7]),
        (make("weekdays"), [0, 1, 2, 3, 4, 7]),
        (make("weekly", weekday=2), [2]),
        (make("once", day="2026-12-30"), [2]),
    ],
)
def test_each_kind_is_due_on_its_days_only(s, runs):
    due = [d for d in range(8) if (got := schedules.due(s, at(d, 9, 1))) and got[0] == at(d)]
    assert due == runs


@pytest.mark.parametrize(
    "now, expected",
    [
        (at(0, 8, 59), None),
        (at(0, 9, 0), False),
        (at(0, 10, 0), False),  # an hour late: still run
        (at(0, 10, 1), True),  # more than that: missed (D87)
    ],
)
def test_late_is_missed_after_an_hour(now, expected):
    got = schedules.due(make(), now)
    assert (got and got[1]) == expected


def test_after_a_long_sleep_only_the_newest_run_is_missed():
    s = make()
    got = schedules.due(s, at(12, 8, 0))
    assert got == (at(11), True)
    s.last = got[0].date().isoformat()
    assert schedules.due(s, at(12, 8, 1)) is None  # nothing piles up
    assert schedules.due(s, at(12)) == (at(12), False)


def test_a_clock_set_back_never_starts_a_day_twice():
    s = make()
    s.last = "2026-12-29"
    for now in (at(1, 9), at(1, 11), at(0, 9), at(0, 9, 30)):
        assert schedules.due(s, now) is None, now
    assert schedules.next_run(s, at(0, 8)) == at(2)


def test_the_change_to_winter_time_shows_a_time_twice_and_runs_once():
    s = make(time="02:30", now=datetime(2026, 10, 24, 12, 0))
    first = datetime(2026, 10, 25, 2, 30)
    got = schedules.due(s, first)
    assert got == (first, False)
    s.last = "2026-10-25"
    # the hour is repeated: the wall clock goes back to 02:00 and passes 02:30 again
    for now in (datetime(2026, 10, 25, 2, 0), first, datetime(2026, 10, 25, 3, 0)):
        assert schedules.due(s, now) is None


def test_the_change_to_summer_time_skips_a_time_and_still_runs_it():
    s = make(time="02:30", now=datetime(2027, 3, 27, 12, 0))
    # 01:59 is followed by 03:00: the run of 02:30 is found half an hour "late"
    assert schedules.due(s, datetime(2027, 3, 28, 1, 59)) is None
    assert schedules.due(s, datetime(2027, 3, 28, 3, 0)) == (datetime(2027, 3, 28, 2, 30), False)
    # A323: exactly 02:00 is found just over an hour late at 03:00, so it is missed, not run
    s = make(time="02:00", now=datetime(2027, 3, 27, 12, 0))
    assert schedules.due(s, datetime(2027, 3, 28, 3, 0, 10))[1] is True


def test_nothing_due_before_it_was_made_or_while_off():
    s = make(now=at(0, 9, 0) + timedelta(seconds=30))
    assert schedules.due(s, at(0, 9, 1)) is None  # 9:00 was before the schedule: not "missed"
    assert schedules.next_run(s, at(0, 9, 1)) == at(1)
    s.on = False
    assert schedules.due(s, at(1)) is None and schedules.next_run(s, at(0)) is None


def test_once_in_the_past_is_refused_and_has_no_next_run_afterwards():
    with pytest.raises(schedules.ScheduleError, match="passed"):
        make("once", day="2026-12-27")
    s = make("once", day="2026-12-28")
    assert schedules.next_run(s, MONDAY) == at(0)
    s.last = "2026-12-28"
    assert schedules.next_run(s, MONDAY) is None and schedules.due(s, at(0, 9, 5)) is None


@pytest.mark.parametrize(
    "kind, time, day",
    [("once", "09:00", ""), ("once", "09:00", "2026-13-01"), ("daily", "24:00", "")],
)
def test_a_day_or_time_that_does_not_exist_is_refused(kind, time, day):
    with pytest.raises(schedules.ScheduleError):
        make(kind, time, day)


def test_saved_and_read_back(tmp_path):
    s = make("weekly", weekday=4)
    schedules.save(tmp_path, [s])
    assert schedules.read(tmp_path) == ([s], None)
    assert [p.name for p in tmp_path.iterdir()] == ["schedules.json"]


def _entry(**changes):
    return make().model_dump(mode="json") | changes


def test_the_same_id_twice_is_damaged(tmp_path):
    one = _entry()
    (tmp_path / "schedules.json").write_text(json.dumps({"schedules": [one, one]}), "utf-8")
    assert schedules.read(tmp_path)[0] == [] and schedules.read(tmp_path)[1]


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        json.dumps([]),
        json.dumps({"schedules": [_entry(approved=True)]}),  # a foreign field
        json.dumps({"schedules": [], "extra": 1}),
        json.dumps({"schedules": [_entry(id=f"{i:08x}") for i in range(11)]}),  # too many
        json.dumps({"schedules": [_entry(task="x" * 2001)]}),  # too long
        json.dumps({"schedules": [_entry(task="")]}),
        json.dumps({"schedules": [_entry(time="9am")]}),
        json.dumps({"schedules": [_entry(since="yesterday")]}),
        json.dumps({"schedules": [_entry(since="2026-12-28T08:00:00+00:00")]}),
        json.dumps({"schedules": [_entry(kind="hourly")]}),
        # A320: dates that do not exist, or that overflow the arithmetic done with them later
        json.dumps({"schedules": [_entry(last="2026-99-99")]}),
        json.dumps({"schedules": [_entry(last="9999-12-31")]}),
        json.dumps({"schedules": [_entry(kind="once", date="9999-12-31")]}),
        json.dumps({"schedules": [_entry(since="0001-01-01 00:00:00")]}),
        json.dumps({"schedules": [_entry(run={"at": "yesterday", "status": "started"})]}),
        json.dumps({"schedules": [_entry(run={"at": "0001-01-01", "status": "started"})]}),
        json.dumps({"schedules": [_entry(run={"at": "3001-01-01", "status": "started"})]}),
        json.dumps({"schedules": [_entry(run={"at": "x", "status": "ok", "task_id": ".."})]}),
    ],
)
def test_a_damaged_file_runs_nothing_and_is_never_written_over(tmp_path, content):
    path = tmp_path / "schedules.json"
    path.write_text(content, encoding="utf-8")
    entries, warning = schedules.read(tmp_path)
    assert entries == [] and "damaged" in warning
    with pytest.raises(schedules.ScheduleError, match="Nothing was changed"):
        schedules.load(tmp_path)
    assert path.read_text("utf-8") == content


def test_a_save_waits_for_a_file_another_program_holds(tmp_path, monkeypatch):  # A318
    real, refused = os.replace, []

    def held(new, path):
        if len(refused) < 3:
            refused.append(path)
            raise PermissionError("held by a scanner")
        real(new, path)

    monkeypatch.setattr(os, "replace", held)
    schedules.save(tmp_path, [make()])
    assert len(refused) == 3 and len(schedules.load(tmp_path)) == 1
