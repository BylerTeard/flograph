"""The clock, for anything whose answer depends on what day it is.

A step that keeps the last 30 days gives a different answer tomorrow, with
nothing in the flow or on disk having moved. Whoever works out such an answer
says so here, and the run it happens in keeps the date beside the result
(`flograph.sources`), to compare with the day Run is next pressed.

Outside a run nobody is listening, and nothing happens. (Most of flograph's
own steps are worked out from outside: see `flograph.dated`.)
"""
from __future__ import annotations

import datetime
import os
import threading
import time
from typing import Optional

DAY, MINUTE = "day", "minute"
#: The day each of these began on, for an answer that moves no oftener.
WEEK, MONTH, YEAR = "week", "month", "year"
#: Never the same twice: for a step that could do only part of what it was
#: asked to, and is to be run again although nothing has changed.
AGAIN = "again"

#: The variable in which `flograph.unattended` tells the run it starts, and all
#: that this one starts, when it began.
BEGAN = "FLOGRAPH_RUN_BEGAN"

_here = threading.local()


def note_day() -> None:
    """The step on this thread goes by today's date."""
    note(DAY)


def note_minute() -> None:
    """The step on this thread goes by the time of day."""
    note(MINUTE)


def note(what: str) -> None:
    """The step on this thread goes by the week, month or year it is, and
    not by the day in it. Or by any other of the names above."""
    noted = getattr(_here, "noted", None)
    if noted is not None:
        noted.add(what)


def tick(what: str, day: "Optional[datetime.date]" = None) -> int:
    """Where that part of the clock stands, now or on a `day`. It is what is
    kept beside a result, so that a changed number means a changed answer."""
    if what == AGAIN:
        return time.time_ns()
    if what == MINUTE:
        return int(time.time() // 60)
    day = day or datetime.date.today()
    if what == WEEK:
        day -= datetime.timedelta(days=day.weekday())
    elif what in (MONTH, YEAR):
        day = day.replace(day=1, month=1 if what == YEAR else day.month)
    return day.toordinal()


def run_began() -> datetime.datetime:
    """The moment that a report bears, on its pages and in its name. The one
    of 23:58 is of that day, however long it takes, or the next one would be
    saved over it. In the window, where nobody has said, it is now."""
    try:
        return datetime.datetime.fromisoformat(os.environ.get(BEGAN, ""))
    except ValueError:
        return datetime.datetime.now()


def listen(noted: "Optional[set[str]]") -> None:
    """Collect what is noted on this thread into `noted`, until None."""
    _here.noted = noted
