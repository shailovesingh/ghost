"""The owner's scheduled tasks: `data/schedules.json`, and "what is due" (D85-D87).

Only the owner changes the file, on the page of `ghost ui`, which is also the only thing that runs
a schedule. No tool reaches the data folder and nothing in the registry imports this module. A
schedule holds a request and a time, never an approval: a run asks what any task asks.

Times are the computer's local wall-clock time, without a zone, and the clock is a parameter. A
schedule runs at most once a day, so the date of the last start (`last`, saved **before** the run)
is all it takes not to start twice after a crash, a clock set back or the change to winter time.
"""

from __future__ import annotations

import os
import secrets
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ghost import platform
from ghost.agent.store import TASK_CHARS

FILE = "schedules.json"
MAX_SCHEDULES = 10
LATE = timedelta(hours=1)  # later than this is missed, not caught up (D87)
REPORT_CHARS = 8000  # of the last run's report, kept until the next run
TIME = r"^([01]\d|2[0-3]):[0-5]\d$"
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
Kind = Literal["once", "daily", "weekdays", "weekly"]


class ScheduleError(Exception):
    """The schedule cannot be made or saved. The message is safe to show."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _year(day: date) -> None:
    """A320: a year at an end of the calendar overflows the arithmetic done with it later, and
    Windows cannot convert a local time after 3000 (A327)."""
    if not 1971 <= day.year < 3000:
        raise ValueError("a year out of range")


def _local(v: str) -> str:
    """A local wall-clock time, as `moment` writes it."""
    at = datetime.fromisoformat(v)
    if at.tzinfo is not None:
        raise ValueError("a time with a zone")
    _year(at)
    return v


class Run(_Strict):
    """The last run: kept so that it is there when the browser was closed."""

    at: str = Field(max_length=40)
    status: str = Field(max_length=40)  # "started", a task's outcome, or "did not start"
    report: str = Field(default="", max_length=REPORT_CHARS)
    task_id: str = Field(default="", pattern=r"^([0-9a-f]{8})?$")  # of a run that can be resumed

    @field_validator("at")
    @classmethod
    def _at_moment(cls, v: str) -> str:
        return _local(v)


class Schedule(_Strict):
    id: str = Field(pattern=r"^[0-9a-f]{8}$")
    task: str = Field(min_length=1, max_length=TASK_CHARS)
    kind: Kind
    time: str = Field(pattern=TIME)
    date: str = ""  # `once` only: YYYY-MM-DD
    weekday: int = Field(default=0, ge=0, le=6)  # `weekly` only: 0 is Monday
    on: bool = True
    since: str  # when it was made or turned on: nothing due before that is run or missed
    last: str = Field(default="", pattern=r"^(\d{4}-\d\d-\d\d)?$")  # the day last dealt with
    note: str = Field(default="", max_length=300)  # why the last due run did not happen
    run: Run | None = None

    @field_validator("since")
    @classmethod
    def _moment(cls, v: str) -> str:
        return _local(v)

    @model_validator(mode="after")
    def _day(self) -> Schedule:
        if self.kind == "once" or self.date:
            _year(date.fromisoformat(self.date))
        if self.last:
            _year(date.fromisoformat(self.last))  # the pattern lets 2026-99-99 through
        return self


class _Stored(_Strict):
    schedules: list[Schedule] = Field(max_length=MAX_SCHEDULES)

    @model_validator(mode="after")
    def _unique(self) -> _Stored:
        if len({s.id for s in self.schedules}) != len(self.schedules):
            raise ValueError("an id twice")
        return self


def read(data_dir: Path) -> tuple[list[Schedule], str | None]:
    """(the schedules, a warning). A file that cannot be read or is damaged holds nothing."""
    path = data_dir / FILE
    try:
        return _Stored.model_validate_json(path.read_bytes()).schedules, None
    except FileNotFoundError:
        return [], None
    except (OSError, ValueError):
        return [], f"{path} is damaged or unreadable: no schedule runs"


def load(data_dir: Path) -> list[Schedule]:
    """The schedules, before a change. A damaged file is never written over."""
    entries, warning = read(data_dir)
    if warning:
        raise ScheduleError(f"{warning}. Nothing was changed: repair or delete that file first")
    return entries


def save(data_dir: Path, entries: list[Schedule]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    temp = data_dir / f"{FILE}.{secrets.token_hex(4)}.tmp"
    try:
        with open(temp, "x", encoding="utf-8") as f:
            f.write(_Stored(schedules=entries).model_dump_json(indent=2))
            f.flush()
            os.fsync(f.fileno())
        platform.replace_file(temp, data_dir / FILE)
    except OSError as e:
        raise ScheduleError(f"could not save the schedules: {e}") from None
    finally:
        temp.unlink(missing_ok=True)


def moment(now: datetime) -> str:
    return now.isoformat(sep=" ", timespec="seconds")


def new(task: str, kind: Kind, at: str, day: str, weekday: int, now: datetime) -> Schedule:
    try:
        s = Schedule(
            id=secrets.token_hex(4),
            task=task,
            kind=kind,
            time=at,
            date=day if kind == "once" else "",
            weekday=weekday if kind == "weekly" else 0,
            since=moment(now),
        )
    except ValueError:
        raise ScheduleError("that is not a valid request, day or time") from None
    if kind == "once" and _at(s, date.fromisoformat(s.date)) <= now:
        raise ScheduleError("that time has passed")
    return s


def _at(s: Schedule, day: date) -> datetime:
    return datetime.combine(day, time.fromisoformat(s.time))


def _runs_on(s: Schedule, day: date) -> bool:
    if s.kind == "once":
        return day.isoformat() == s.date
    if s.kind == "weekdays":
        return day.weekday() < 5
    return s.kind == "daily" or day.weekday() == s.weekday


def due(s: Schedule, now: datetime) -> tuple[datetime, bool] | None:
    """The newest time `s` should have started and has not been dealt with, and whether it is now
    too late for it (missed). Older ones are forgotten: after a holiday nothing piles up."""
    if not s.on:
        return None
    if s.kind == "once":
        at = _at(s, date.fromisoformat(s.date))
    else:
        days = (now.date() - timedelta(days=back) for back in range(8))
        at = next((_at(s, d) for d in days if _runs_on(s, d) and _at(s, d) <= now), None)
    if at is None or at > now or at < datetime.fromisoformat(s.since):
        return None
    if at.date().isoformat() <= s.last:
        return None
    return at, now - at > LATE


def next_run(s: Schedule, now: datetime) -> datetime | None:
    if not s.on:
        return None
    if s.kind == "once":
        start = date.fromisoformat(s.date)
    else:
        start = max(now.date(), date.fromisoformat(s.last) if s.last else now.date())
    for ahead in range(9):
        day = start + timedelta(days=ahead)
        if _runs_on(s, day) and _at(s, day) > now and day.isoformat() > s.last:
            return _at(s, day)
    return None


def words(s: Schedule) -> str:
    """When it runs, as the page says it."""
    how = {
        "once": f"Once, on {s.date}",
        "daily": "Every day",
        "weekdays": "Monday to Friday",
        "weekly": f"Every {DAYS[s.weekday]}",
    }[s.kind]
    return f"{how} at {s.time}"
