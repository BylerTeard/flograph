"""What a run with nobody there leaves behind.

Every unattended run has a record,
`<user folder>/runs/<flow>/<number>-<when>-<pid>.jsonl`, and beside it a log of
the same name for people. The record is only ever added to, a line at a time and
written at once, so whatever ends a run, what it had done by then can be read.
Two processes write it by turns: the one that watches over the run
(`flograph.unattended`) and the one that carries it out (`engine.headless`, with
`--record`).

A line is one JSON object. `do` says what it is about, `at` when it was
written:

    process   whoever writes from here on: pid, and when that began
    start     flow, version, by, schedule, values, key, limit, due
    begins    a step starts                 (each of these with id and label)
    ends      a step is over: outcome, seconds
    failed    says, trace
    lost      says                          what ctx.lost said
    left_out  says                          why it isn't run
    saved     when, changed, behind         a saved result answered for it
    read      path, when, sig
    wrote     path, report, of              of: the row it is for
    no_report of                            a row that got none
    finish    code, says, not_reached, not_made
    note      path                          a note put beside an old report
    news      title, says                   what there is to tell somebody

A record without `finish` whose processes have gone is of a run that stopped
in the middle, and the `begins` without an `ends` say where.

No key gets in. Every text goes through `secrets.hide` in here, so that no
caller can forget to.

Qt-free, and without pandas: see `flograph.unattended`.
"""
from __future__ import annotations

import hashlib
import json
import linecache
import os
import re
import sys
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Union

from flograph import secrets
from flograph.core.recovery import _started_ms, _still_running
from flograph.paths import user_data_dir

#: How many runs of a flow are kept, and always the last good one: for as many
#: sets of values, or a flow that runs for another day each time keeps them all.
RUNS_KEPT = 30
#: How long a log may get. What steps print is left out from there on, but
#: for the last lines of one that fails.
LOG_BYTES = 1_000_000
LAST_LINES = 200
#: And how much all of it may come to. The oldest logs go first.
ALL_BYTES = 50_000_000
#: The most of one line, or of one traceback, that is written down.
_LONGEST_LINE, _LONGEST_TRACE = 2_000, 20_000

WORKED, AMBER, NOTHING = "worked", "amber", "nothing"
FAILED, STOPPED, RUNNING = "failed", "stopped", "running"
#: the outcomes of a run that did its work
GOOD = (WORKED, AMBER)
#: What a Run Flow says it left out, "3 of 40 rows failed", has this in it: a
#: report that somebody waits for was not made. See `unattended._news`.
ROWS_FAILED = "rows failed"
#: And this, where there was not a row to make one for.
NO_ROWS = "has no rows, so nothing was run"

Moment = Union[datetime, float, int, str, None]

_MONTHS = ("January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December")
_NAME = re.compile(r"(\d{5,})-(\d{8}-\d{6})-\d+\.(?:jsonl|log)")
#: How the files end that hold what a run prints while it goes on.
PRINTED = ".out"
#: A line of a record, wherever it has ended up.
RECORDED = '{"do": "'
#: Where a line of code is from, in a traceback, and that line under it.
_CODE = re.compile(
    r'([ |]*)File "([^"\n]*)", line (\d{1,9})\b.*\n\1 \s*(\S.*)')


# ------------------------------------------------------------------- in words

def day_in_words(when: datetime) -> str:
    """26 December 2026, whatever language the PC speaks."""
    return f"{when.day} {_MONTHS[when.month - 1]} {when.year}"


def moment_in_words(when: datetime) -> str:
    return f"{day_in_words(when)} at {when:%H:%M}"


def span_in_words(seconds: float) -> str:
    """45 seconds, 5 minutes, 2 hours, 1 hour 30 minutes."""
    seconds = round(seconds)
    if seconds < 120:
        return f"{seconds} second{'' if seconds == 1 else 's'}"
    hours, minutes = divmod(round(seconds / 60), 60)
    parts = [f"{n} {what}{'' if n == 1 else 's'}"
             for n, what in ((hours, "hour"), (minutes, "minute")) if n]
    return " ".join(parts)


def names_in_words(labels: Iterable[str]) -> str:
    """[Total] and [Load orders]"""
    names = [f"[{label}]" for label in dict.fromkeys(labels)]
    return " and ".join([", ".join(names[:-1]), names[-1]]
                        if len(names) > 1 else names)


def _moment(value: Any) -> Optional[datetime]:
    """A time as this PC's clock shows it, from whatever it is given as."""
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        elif isinstance(value, (int, float)):
            value = datetime.fromtimestamp(value)
        if isinstance(value, datetime):
            return (value.astimezone().replace(tzinfo=None) if value.tzinfo
                    else value)
    except (ValueError, OSError, OverflowError):
        pass
    return None


def _written(value: Moment) -> Optional[str]:
    """That time for the record, with its distance from UTC: 02:30 comes twice
    on the night the clocks go back."""
    when = _moment(value)
    try:
        return when and when.astimezone().isoformat(timespec="milliseconds")
    except (ValueError, OSError, OverflowError):
        return None


# ------------------------------------------------------------ where they are

def folder(flow: str | os.PathLike) -> Path:
    """Where the runs of this flow are. The same for every way of writing the
    path of one file."""
    full = os.path.abspath(flow)
    digest = hashlib.sha1(os.path.normcase(full).encode(
        "utf-8", "surrogatepass")).hexdigest()[:8]
    return user_data_dir() / "runs" / f"{Path(full).stem[:60]}-{digest}"


def new_path(flow: str | os.PathLike) -> Path:
    """The record of a run that starts now, in this process. They are numbered,
    because the later one is not always the one with the later time: a PC is
    taken to another time zone, and its clock is put right."""
    number = max((number for number, *_rest in _named(flow)), default=0) + 1
    return folder(flow) / (f"{number:05}-{time.strftime('%Y%m%d-%H%M%S')}"
                           f"-{os.getpid()}.jsonl")


def key(values: Mapping[str, str]) -> str:
    """The same for two runs that were given the same values."""
    return hashlib.sha1(json.dumps(sorted(values.items())).encode()
                        ).hexdigest()[:8]


# ------------------------------------------------------------------ writing

class _Code:
    """Goes through a text line by line, and leaves nothing of the texts in the
    lines of code that a traceback in it shows: a password typed there has no
    name to go by. `source` is the code of the step, which is in no file."""

    def __init__(self, source: str = "") -> None:
        self._source, self._frame, self._begun = source, "", False

    def __call__(self, line: str) -> str:
        if self._begun and not line.replace("|", "").strip():
            return line         # there can be an empty one in a call
        at = _CODE.fullmatch(f"{self._frame}\n{line}")
        if at is None:
            self._frame, self._begun = line, False
            return line
        if self._begun:         # more of the same call, or the ~~~^^^ under it
            return line if not at[4].strip("~^ ") else line[:-len(at[4])] + "…"
        # a step can say 'File "orders.csv", line 12' and list what is wrong
        self._begun = at[2].startswith("<") or at[2].endswith((".py", ".pyw"))
        source = self._source if at[2].startswith("<node:") else ""
        if at[2].endswith(".py"):       # anything can be printed like this
            with suppress(Exception):
                source = "".join(linecache.getlines(at[2]))
        return line[:-len(at[4])] + secrets.without_texts(at[4], source,
                                                          int(at[3]))


class Writer:
    """Adds to the record of one run and to its log.

    Nothing in here raises. A run is not to fail because its record can't be
    written, so that costs one line on stderr and the log. The lines of the
    record itself go to `instead`, or are kept here for `run`.
    """

    def __init__(self, path: str | os.PathLike,
                 instead: Optional[Callable[[str], None]] = None) -> None:
        self._unwritten: list[str] = []
        self._instead = instead
        self.path = Path(path)
        self.log = self.path.with_suffix(".log")
        self._known: frozenset[str] = frozenset()
        self._lock = threading.RLock()
        self._held: dict[str, deque] = {}
        self._code: dict[str, _Code] = {}       # {a step: what it prints}
        self._dropped = 0
        self._files: dict[Path, Any] = {}
        #: how long the log is, as far as this process knows
        self.size = 0
        # Asked before there is a file: whoever finds one without this in it
        # can't tell that somebody is at work on it.
        pid = os.getpid()
        began = _started_ms(pid) or 0
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            for file in (self.path, self.log):
                # unbuffered: each line is on its way before the next step is
                self._files[file] = open(file, "ab", buffering=0)
            self.size = self.log.stat().st_size
        except OSError as exc:
            self._give_up(exc)
        self._add("process", pid=pid, began=began)

    def hide(self, known: Iterable[str]) -> None:
        """These secrets are to be hidden wherever they turn up: what the flow
        can reach (`secrets.values`) and what is typed into it
        (`secrets.typed`). Whatever looks like a key is hidden without."""
        self._known = secrets.spelt(known)

    @property
    def works(self) -> bool:
        """Whether there is a record to speak of."""
        return bool(self._files)

    def run(self) -> "Run":
        """The run as far as it is known."""
        return read(self.path, self._unwritten)

    def take_in(self, lines: list[str]) -> None:
        """What the other process could not write into the record itself."""
        for line in ["", *lines]:       # the last one there may have no end
            self._record(line)
        self._say("Part of this log is missing: for a while it could not be "
                  "written.")

    def close(self) -> None:
        with self._lock:
            for file in self._files.values():
                file.close()
            self._files = {}

    # ---- the run

    def start(self, flow: str | os.PathLike, version: str, by: str,
              schedule: str = "", values: Optional[Mapping[str, str]] = None,
              limit_minutes: float = 0, due: Moment = None,
              boxed: Iterable[str] = ()) -> None:
        """`by` is "schedule", "hand" for one that somebody wanted in between,
        or "command" where there is no schedule. `due` is when it should have
        started, and `boxed` as `secrets.for_a_box` has it."""
        values, now, planned = dict(values or {}), datetime.now(), _moment(due)
        shown = {name: secrets.mark(value) if name in boxed
                 or secrets.is_secret_value(name, value) else self._clean(value)
                 for name, value in values.items()}
        full = os.path.abspath(flow)
        self._add("start", flow=full, version=version, by=by,
                  schedule=schedule, values=shown, key=key(values),
                  limit=limit_minutes, due=_written(planned))
        self._say(f"{Path(full).stem}, run by flograph {version}")
        self._say(full)
        self._say(f"Planned for {moment_in_words(planned)}, started on "
                  f"{day_in_words(now)} at {now:%H:%M:%S}." if planned else
                  f"Started by hand on {day_in_words(now)} at "
                  f"{now:%H:%M:%S}." if by == "hand" else
                  f"Started on {day_in_words(now)} at {now:%H:%M:%S}.")
        for name, value in shown.items():
            self._say(f"With {name} = {value}")
        if limit_minutes:
            self._say("It is ended if it takes longer than "
                      f"{span_in_words(limit_minutes * 60)}.")

    def begins(self, node_id: str, label: str) -> None:
        self._add("begins", node_id, label)
        self._say("starts", label)

    def ends(self, node_id: str, label: str, outcome: str,
             seconds: float) -> None:
        """`outcome` is ran, saved, failed or cancelled."""
        self._add("ends", node_id, label, outcome=outcome,
                  seconds=round(seconds, 3))
        if outcome == "ran":
            self._say(f"done in {seconds:.1f} s", label)
        if outcome != "failed":     # what it printed last is told by `failed`
            self._held.pop(label, None)

    def says(self, label: str, text: str) -> None:
        """What a step printed or logged. In the log, not in the record."""
        shown = self._clean(label)
        code = self._code.setdefault(label, _Code())
        for line in str(text).splitlines() or [""]:
            line = (f"{time.strftime('%H:%M:%S')} [{shown}] "
                    f"{self._clean(code(line))}")
            with self._lock:
                if self._files and self.size > LOG_BYTES:
                    self._dropped += 1
                    self._held.setdefault(
                        label, deque(maxlen=LAST_LINES)).append(line)
                else:
                    self._log(line)

    def failed(self, node_id: str, label: str, message: str,
               traceback: str = "", source: str = "") -> None:
        """`source`: the code of the step, if it isn't one of flograph's."""
        traceback = "\n".join(map(_Code(source), traceback.splitlines()))
        traceback = self._clean(traceback[-_LONGEST_TRACE:].replace(
            f"<node:{node_id}>", f"[{label}]"), _LONGEST_TRACE)
        self._add("failed", node_id, label, says=self._clean(message),
                  trace=traceback)
        with self._lock:
            for line in self._held.pop(label, ()):
                self._dropped -= 1
                self._log(line)
        self._say(f"FAILED: {message}", label)
        for line in traceback.splitlines():
            self._log("    " + line)

    def lost(self, node_id: str, label: str, message: str) -> None:
        self._add("lost", node_id, label, says=self._clean(message))
        self._say(f"left something out: {message}", label)

    def left_out(self, node_id: str, label: str, why: str) -> None:
        self._add("left_out", node_id, label, says=self._clean(why))
        self._say(f"not run: {why}", label)

    def used_saved(self, node_id: str, label: str, when: Moment = None,
                   changed_since: bool = False, behind: bool = False) -> None:
        """A saved result answered for this step. `changed_since` says that
        the file it was made from is another one by now, `behind` that it
        belongs to other settings than the step, or one above it, has now."""
        made = _moment(when)
        self._add("saved", node_id, label, when=_written(made),
                  changed=bool(changed_since), behind=bool(behind))
        self._say("its saved result is used"
                  + (" although its settings, or something above it, have "
                     "changed since" if behind else "")
                  + (f", from {moment_in_words(made)}" if made else "")
                  + (", and the file it came from has changed since"
                     if changed_since else ""), label)

    def read(self, node_id: str, label: str, path: str, saved: Moment = None,
             sig: Any = None) -> None:
        """`saved` is when the file was written, and `sig` what `sources` goes
        by to tell whether it has changed (`read["sig"]`)."""
        when = _moment(saved)
        self._add("read", node_id, label, path=self._clean(path),
                  when=_written(when), sig=sig)
        self._say(f"read {path}"
                  + (f", saved on {moment_in_words(when)}" if when else ""),
                  label)

    def wrote(self, node_id: str, label: str, path: str,
              report: bool = False, of: str = "") -> None:
        """`report` for a report somebody may be waiting for: a run that
        doesn't make it again leaves a note beside it. `of` tells the reports
        of one step apart, where it makes one for each row."""
        self._add("wrote", node_id, label, path=self._clean(path),
                  report=bool(report), of=self._clean(of))
        self._say(f"wrote {path}", label)

    def no_report(self, node_id: str, label: str, of: str) -> None:
        self._add("no_report", node_id, label, of=self._clean(of))

    def finish(self, code: int, sentence: str, not_reached: int = 0,
               not_made: Iterable[tuple[str, str]] = ()) -> None:
        not_made = [(node_id, self._clean(label))
                    for node_id, label in not_made]
        self._add("finish", code=code, says=self._clean(sentence),
                  not_reached=not_reached, not_made=not_made)
        if self._dropped:
            self._say(f"{self._dropped:,} lines that steps printed are left "
                      f"out: a log is {LOG_BYTES // 1_000_000} MB at most.")
        if not_made:
            self._say("Not made: "
                      + names_in_words(label for _id, label in not_made))
        if code == 0 and self._same_files():
            sentence = (f"{sentence.rstrip('.')}. No file it is known to read "
                        f"has changed since the last run.")
        self._say(sentence)

    # ---- after it

    def note(self, path: str, still: bool = False) -> None:
        """A note stands beside a report that was not made again. `still`: it
        should be gone by now, and could not be removed."""
        self._add("note", path=str(path))
        self._say(f"An old note could not be removed: {path}" if still else
                  f"A note was put beside the old report: {path}")

    def news(self, title: str, text: str) -> None:
        """What there is to tell somebody about this run."""
        self._add("news", title=self._clean(title), says=self._clean(text))

    def remark(self, text: str) -> None:
        """Something flograph itself has to say, in the log alone."""
        for line in map(_Code(), str(text)[:_LONGEST_TRACE].splitlines()):
            self._say(line)

    # ---- lines

    def _same_files(self) -> bool:
        now = self.run()
        before = next((run for run in runs(now.flow) if run.outcome in GOOD
                       and run.path != self.path and run.same_as(now)), None)
        files = {(e.path, e.sig) for e in now.read}
        return bool(files and before and all(sig for _path, sig in files)
                    and files == {(e.path, e.sig) for e in before.read})

    def _clean(self, text: str, longest: int = _LONGEST_LINE) -> str:
        text = str(text)
        if len(text) > longest:
            text = text[:longest] + "…"
        return secrets.hide_cut(text, self._known)

    def _add(self, do: str, node_id: str = "", label: str = "",
             **said: Any) -> None:
        about = {"id": node_id, "label": self._clean(label)} if node_id else {}
        line = {"do": do, "at": _written(time.time()), **about, **said}
        self._record(json.dumps(line, ensure_ascii=False, default=str))

    def _record(self, line: str) -> None:
        if not self._write(self.path, line):
            (self._instead or self._unwritten.append)(line)

    def _say(self, text: str, label: str = "") -> None:
        text = " ".join(self._clean(text).split("\n"))
        self._log(f"{time.strftime('%H:%M:%S')} "
                  + (f"[{self._clean(label)}] " if label else "") + text)

    def _log(self, line: str) -> None:
        self._write(self.log, line)

    def _write(self, file: Path, line: str) -> bool:
        data = (line + "\n").encode("utf-8", "replace")
        with self._lock:
            if file not in self._files:
                return False
            if file is self.log:
                self.size += len(data)
            try:
                self._files[file].write(data)
            except OSError as exc:
                self._give_up(exc)
            return self.works

    def _give_up(self, exc: OSError) -> None:
        self.close()
        if self._instead is None:       # whoever takes the lines says so
            print(f"The log of this run can't be written: "
                  f"{exc.strerror or exc} ({self.path.parent})",
                  file=sys.stderr)


# ------------------------------------------------------------------ reading

@dataclass(frozen=True)
class Entry:
    """One thing a record says about a step. Only what goes with the list it
    is in has a value."""

    node_id: str
    label: str
    outcome: str = ""       # steps: ran | saved | failed | cancelled, "" for
    #                         one that has begun and not ended
    seconds: float = 0.0    # steps
    says: str = ""          # failed, lost, left_out
    trace: str = ""         # failed
    path: str = ""          # read, wrote
    when: Optional[datetime] = None     # read: when that file was saved;
    #                                     saved: when that result was made
    changed: bool = False   # saved: what it came from has changed since
    behind: bool = False    # saved: its settings, or something above it, have
    report: bool = False    # wrote
    of: str = ""            # wrote, no_report
    sig: str = ""           # read


@dataclass
class Run:
    """One run, as its record tells it. Times are this PC's own, with no
    offset, to be compared with `datetime.now()`."""

    path: Path
    log: Path
    flow: str = ""
    version: str = ""
    by: str = ""                        # "schedule" | "hand" | "command"
    schedule: str = ""                  # its id
    values: dict[str, str] = field(default_factory=dict)
    key: str = ""                       # the same for the same values
    limit_minutes: float = 0.0
    due: Optional[datetime] = None
    started: Optional[datetime] = None
    ended: Optional[datetime] = None
    seconds: float = 0.0
    code: Optional[int] = None          # None: no last line
    sentence: str = ""
    outcome: str = STOPPED  # worked | amber | nothing | failed | stopped | running
    steps: list[Entry] = field(default_factory=list)
    failed: list[Entry] = field(default_factory=list)
    lost: list[Entry] = field(default_factory=list)
    left_out: list[Entry] = field(default_factory=list)
    saved: list[Entry] = field(default_factory=list)
    read: list[Entry] = field(default_factory=list)
    wrote: list[Entry] = field(default_factory=list)
    no_report: list[Entry] = field(default_factory=list)
    not_reached: int = 0
    not_made: list[tuple[str, str]] = field(default_factory=list)  # (id, label)
    notes: list[str] = field(default_factory=list)  # beside old reports
    news: tuple[str, str] = ("", "")    # what somebody was told: title, line
    #: its processes: pid, and when that one began
    processes: list[tuple[int, int]] = field(default_factory=list)

    def at_work(self) -> list[Entry]:
        """The steps that had begun and not ended."""
        return [step for step in self.steps if not step.outcome]

    def same_as(self, other: "Run") -> bool:
        """Whether that run was for the same purpose."""
        return (self.schedule, self.key) == (other.schedule, other.key)


def stopped_at(run: Run) -> str:
    """", at [Load orders]", or "" when it was between two steps."""
    at = names_in_words(step.label for step in run.at_work())
    return f", at {at}" if at else ""


def read(path: str | os.PathLike, more: Iterable[str] = ()) -> Run:
    """The run that this is the record of. Whatever state the file is in, what
    can be made out of it is there and nothing is raised. `more`: lines that
    are not in it, because it couldn't be written."""
    path = Path(path)
    run = Run(path, path.with_suffix(".log"))
    named = _NAME.fullmatch(path.name)
    if named:       # for one that lost its first lines
        run.started = _moment(named[2].replace("-", "T"))
    try:
        lines = path.read_bytes().splitlines()
    except OSError:
        lines = []
    steps: dict[str, Entry] = {}
    for line in [*lines, *more]:
        try:
            said = json.loads(line)
            _take(run, steps, said)
        except (ValueError, TypeError, AttributeError, KeyError,
                OverflowError, RecursionError):
            continue                # cut off in the middle, or not ours
    run.steps = list(steps.values())
    if run.started and run.ended:
        run.seconds = max(0.0, (run.ended - run.started).total_seconds())
    run.outcome = _outcome(run)
    if run.outcome == STOPPED:
        run.sentence = f"flograph stopped in the middle{stopped_at(run)}."
    return run


def _take(run: Run, steps: dict[str, Entry], said: dict) -> None:
    """What one line adds."""
    do, at = said["do"], _moment(said.get("at"))
    if do == "process":
        run.processes.append((int(said["pid"]), int(said["began"])))
    elif do == "start":
        run.flow = str(said["flow"])
        run.version = str(said.get("version") or "")
        run.by = str(said.get("by") or "")
        run.schedule = str(said.get("schedule") or "")
        run.values = {str(k): str(v) for k, v in
                      (said.get("values") or {}).items()}
        run.key = str(said.get("key") or "")
        run.limit_minutes = float(said.get("limit") or 0)
        run.due, run.started = _moment(said.get("due")), at or run.started
    elif do == "finish":
        code = int(said["code"])
        run.sentence = str(said.get("says") or "")
        run.not_reached = int(said.get("not_reached") or 0)
        run.not_made = [(str(n), str(label)) for n, label in
                        said.get("not_made") or ()]
        run.code, run.ended = code, at
    elif do == "note":
        run.notes.append(str(said["path"]))
    elif do == "news":
        run.news = str(said["title"]), str(said.get("says") or "")
    elif do in ("begins", "ends"):
        steps[str(said["id"])] = Entry(
            str(said["id"]), str(said.get("label") or ""),
            outcome=str(said.get("outcome") or ""),
            seconds=float(said.get("seconds") or 0))
    elif do in ("failed", "lost", "left_out", "saved", "read", "wrote",
                "no_report"):
        getattr(run, do).append(Entry(
            str(said["id"]), str(said.get("label") or ""),
            says=str(said.get("says") or ""),
            trace=str(said.get("trace") or ""),
            path=str(said.get("path") or ""), when=_moment(said.get("when")),
            changed=bool(said.get("changed")), behind=bool(said.get("behind")),
            report=bool(said.get("report")), of=str(said.get("of") or ""),
            sig=json.dumps(said["sig"]) if said.get("sig") else ""))
        if do == "failed" and str(said["id"]) not in steps:
            # refused before it began, for want of a setting
            steps[str(said["id"])] = Entry(
                str(said["id"]), str(said.get("label") or ""), outcome=FAILED)


def _going(pid: int, began: int) -> bool:
    try:
        return _still_running(pid, began)
    except (ValueError, OverflowError):
        return False            # no number a process can have


def _outcome(run: Run) -> str:
    if run.code is None:
        return (RUNNING if any(_going(*process) for process in run.processes)
                else STOPPED)
    if run.code == 0:
        return AMBER if (run.lost or run.not_made or any(
            saved.behind for saved in run.saved)) else WORKED
    if run.not_made and not (run.failed or run.wrote or run.not_reached):
        return NOTHING
    return FAILED


def is_over(path: str | os.PathLike) -> bool:
    """Whether the last line of this record says how the run went. Reads no
    more than the end of it, to be asked again and again."""
    try:
        with open(path, "rb") as stream:
            stream.seek(max(0, stream.seek(0, os.SEEK_END) - 64_000))
            lines = stream.read().splitlines()
    except OSError:
        return False
    return bool(lines) and lines[-1].startswith(
        (RECORDED + "finish").encode())


def runs(flow: str | os.PathLike) -> list[Run]:
    """Every run of this flow there is a record of, the newest first."""
    return [read(path) for path in _records(flow)] if flow else []


def last(flow: str | os.PathLike, schedule: Optional[str] = None
         ) -> Optional[Run]:
    """The newest run of this flow, or of this schedule of it, also if it is
    still going. Reads no more records than it has to."""
    for path in _records(flow):
        run = read(path)
        if schedule is None or run.schedule == schedule:
            return run
    return None


def _named(flow: str | os.PathLike) -> list[tuple[int, str, Path]]:
    """`(its number, when, the file)` for each file of a run of this flow."""
    try:
        return [(int(named[1]), named[2], path)
                for path in folder(flow).iterdir()
                if (named := _NAME.fullmatch(path.name))]
    except OSError:
        return []


def _records(flow: str | os.PathLike) -> list[Path]:
    # two that began at once, with other values each, can have one number
    return [path for _number, _when, path in sorted(_named(flow), reverse=True)
            if path.suffix == ".jsonl"]


# ------------------------------------------------------------- keeping it small

def tidy(flow: str | os.PathLike) -> None:
    """Let go of the oldest runs of this flow, and of the oldest logs of all
    flows once they come to too much. The last good run of each kind stays: it
    says which reports somebody is waiting for."""
    good, alike = set(), {}
    for number, run in enumerate(runs(flow)):
        # each of the two: one that left something out may have left the report
        kind = (run.schedule, run.key, run.outcome)
        last_good = (run.outcome in GOOD and kind not in good
                     and alike.setdefault(kind[:2], len(alike)) < RUNS_KEPT)
        good.add(kind)
        if number < RUNS_KEPT or last_good or run.outcome == RUNNING:
            continue
        for suffix in (".log", ".jsonl"):
            _remove(run.path.with_suffix(suffix))
    # What a run prints is gone with it, but not if the power went first. One
    # that is being written loses no more than its name.
    for path in folder(flow).glob("*" + PRINTED):
        _remove(path)
    files = []
    for path in (user_data_dir() / "runs").glob("*/*"):
        try:
            info = path.stat()
        except OSError:
            continue
        if _NAME.fullmatch(path.name):
            files.append((info.st_mtime, info.st_size, path))
    too_much = sum(size for _when, size, _path in files) - ALL_BYTES
    newest = {path.parent: path for _when, _size, path in sorted(files)
              if path.suffix != ".jsonl"}
    for _when, size, path in sorted(files):
        if too_much <= 0:
            break
        if path.suffix != ".jsonl" and path != newest[path.parent]:
            _remove(path)
            too_much -= size


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass                    # somebody is reading it. Next time, then
