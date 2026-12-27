"""A run with nobody there: `flograph run` with a small process beside it.

    flograph run --schedule <user folder>/schedules/<id>.json
    flograph run sales.flograph --var region=North --unattended --timeout 2h

What carries the flow out is an ordinary `flograph run`, in a process of its
own. This one starts it and sees to the end of it, whatever that is. It has to
be another process: a step that never lets go of Python's lock can't be ended
from inside, and a crash can't be told of by what crashed. So

- it keeps a second run of the same flow with the same values from starting,
- it starts the record of the run (`engine.runlog`), which the run then writes,
- it ends the run at its time limit, with everything that had started,
- it finishes the record of a run that couldn't,
- it leaves a note beside a report that should have been made again and wasn't,
  for whoever reads it, and takes that away once it has been,
- it asks Windows to tell the user of a run that went wrong.

Exit codes are those of `flograph run`: 0 all that should run ran, 1 something
failed (a run that was ended, stopped in the middle or made nothing is one of
those), 2 nothing was started.

It never opens the flow, which would run code out of it, and it knows nothing
of Qt and pandas: it sits there for as long as the run takes, and is to take no
memory worth speaking of from it.

Nobody stands in any folder when a schedule runs, so that run is in the folder
of its project. One with `--unattended` is where it was started, as a plain
`flograph run` is.
"""
from __future__ import annotations

import errno
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import traceback
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any, Callable, Iterable, Optional

from flograph import schedules, secrets
from flograph.core.clock import BEGAN
from flograph.engine import runlog
from flograph.engine.runlog import GOOD, RUNNING, Entry, Run, Writer
from flograph.launch import run_command
from flograph.notifications import tell
from flograph.processes import end_process_tree, start_tied
from flograph.version import running_version

WORKED, FAILED, NOT_STARTED = 0, 1, 2

#: How much of what a run printed is looked at when it died, and shown.
_TAIL_BYTES, _TAIL_LINES = 64_000, 20
#: How many seconds a run may stay after it has said how it went.
_STAYS = 30
#: Where somebody finds it who may not know that schedules can be turned off.
_LOOK = ("Open Schedule in flograph. If it isn't in the Run menu, turn "
         "schedules on in the settings.")
#: How Python and its crash handler begin the account of what went wrong.
_CRASH = re.compile(r"^(?:Fatal Python error|Windows fatal exception"
                    r"|Traceback \(most recent call last\))", re.M)


def is_asked_for(argv: list[str]) -> bool:
    """Whether these arguments to `flograph run` are for here."""
    return any(arg.partition("=")[0] in
               ("--schedule", "--unattended", "--timeout", "--no-note")
               for arg in argv) and not {"-h", "--help"} & set(argv)


# --------------------------------------------------------------- what is asked

@dataclass
class Job:
    """What to run, and how."""

    flow: str
    values: dict[str, str] = field(default_factory=dict)
    limit: float = 0                # seconds, 0 for none
    note: bool = True
    schedule: Optional[schedules.Schedule] = None

    @property
    def name(self) -> str:
        return Path(self.flow).stem


def _job(argv: list[str]) -> Job:
    """From the command line. ValueError, in words, if it makes no sense."""
    flow, limit, note, values, rest = "", 0.0, True, {}, list(argv)
    while rest:
        arg, given, value = rest.pop(0).partition("=")
        if arg in ("--schedule", "--timeout", "--var") and not given:
            if not rest:
                raise ValueError(f"{arg} needs a value")
            value = rest.pop(0)
        if arg == "--schedule":
            if flow or values or limit or rest:
                raise ValueError("--schedule says all there is to say, so "
                                 "nothing else can go with it")
            return _scheduled(value)
        if arg == "--timeout":
            limit = _seconds(value)
        elif arg == "--var":
            name, given, value = value.partition("=")
            if not given or not name.isidentifier():
                raise ValueError(f"expected --var name=value, got {name!r}")
            values[name] = value
        elif arg == "--no-note":
            note = False
        elif arg.startswith("-") and arg != "--unattended":
            raise ValueError(f"{arg} can't be used in an unattended run")
        elif arg != "--unattended":
            if flow:
                raise ValueError("only one project file at a time")
            flow = arg + given + value
    if not flow:
        raise ValueError("no project file given")
    return Job(os.path.abspath(flow), values, limit, note)


def _scheduled(path: str) -> Job:
    schedules.use_folder_of(path)       # before anything looks into it
    schedule = schedules.load(path)
    return Job(schedule.flow, schedule.values, schedule.limit_minutes * 60,
               schedule.note, schedule)


def _seconds(text: str) -> float:
    """2h, 90m, 1h30m or 45s."""
    parts = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?",
                         text.strip().lower())
    hours, minutes, seconds = (int(part or 0) for part in
                               (parts.groups() if parts else (0, 0, 0)))
    if not (total := hours * 3600 + minutes * 60 + seconds):
        raise ValueError(f"--timeout is a time like 2h, 90m or 1h30m, not "
                         f"{text!r}")
    return total


# -------------------------------------------------------------------- the run

def main(argv: Optional[list[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):      # neither is there in a task
            stream.reconfigure(errors="replace")
    argv = sys.argv[1:] if argv is None else argv
    try:
        job = _job(argv)
    except ValueError as exc:
        _say(str(exc), FAILED)
        if argv[:1] == ["--schedule"]:
            tell("A scheduled flow was not run",
                 f"Its schedule can't be read. {_LOOK}")
        return NOT_STARTED
    schedule = job.schedule
    if schedule is not None and (schedule.paused or not schedule.is_here):
        _say("This schedule is paused, so nothing was run." if schedule.paused
             else f"This schedule belongs to another computer, "
                  f"{schedule.computer}, so nothing was run.", FAILED)
        if not schedule.paused:     # Windows has it here, so it is this one's
            tell(f"{job.name} was not run", f"Its schedule was made on "
                 f"{schedule.computer}, and this PC has another name. {_LOOK}")
        return NOT_STARTED
    earlier = runlog.runs(job.flow)
    alone, claim = _claim(job)
    going = next((run for run in earlier if run.outcome == RUNNING
                  and run.key == runlog.key(job.values)), None)
    if not alone or going:
        since = (", since " + schedules.since_in_words(
            going.started, datetime.now())) if going else ""
        _say(f"This flow is running already{since}.", FAILED)
        return NOT_STARTED
    with suppress(ValueError):      # ended by a signal, it still tidies up
        signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        return _watch_over(job, earlier)
    finally:
        if claim is not None:
            claim.close()


def _say(text: str, code: int = WORKED) -> None:
    """To whoever started this at a prompt. A task has nobody there."""
    print(text, file=sys.stderr if code else sys.stdout, flush=True)


def _claim(job: Job) -> tuple[bool, Optional[IO]]:
    """`(whether nobody else runs this flow with these values, what says that
    we do)`. A lock on a file, which the system lets go of however this process
    ends. Where there can be none, the records have to do."""
    path = runlog.folder(job.flow) / f"{runlog.key(job.values)}.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        file = open(path, "ab")
    except OSError:
        return True, None
    try:
        if sys.platform == "win32":
            import msvcrt
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        file.close()
        return exc.errno not in (errno.EACCES, errno.EAGAIN,
                                 errno.EDEADLK), None
    return True, file


def _watch_over(job: Job, earlier: list[Run]) -> int:
    record = Writer(runlog.new_path(job.flow))
    due = _due(job.schedule, earlier) if job.schedule else None
    version, boxed = running_version("unknown"), set()
    if job.values:          # or there is nothing to hide in what comes first
        flow = as_saved(job.flow)
        record.hide(secrets.of_a_run(flow, job.values))
        boxed = secrets.for_a_box(flow, job.values)
    record.start(
        job.flow, version, by="command" if job.schedule is None
        else "schedule" if due else "hand",
        schedule=job.schedule.id if job.schedule else "", values=job.values,
        limit_minutes=job.limit / 60, due=due, boxed=boxed)
    with suppress(Exception):       # a project file may hold anything
        _say_what_moved(record, job.flow, earlier, version)
    if os.path.isfile(job.flow):
        _carry_out(job, record)
    else:
        record.finish(NOT_STARTED, "There is no such file. It was moved, "
                                   "renamed or deleted, or the drive it is on "
                                   "can't be reached.")
    _afterwards(_look_at_promises, job, record, earlier)
    run, size = record.run(), record.size
    _afterwards(_see_to_notes, job, record, earlier)
    _afterwards(_tell_of, job, record, earlier)
    if record.size > size:      # as above
        record.remark(run.sentence)
    log = (f"The log is {record.log}" if record.works else
           f"There is no whole log of it: {record.path.parent} can't be "
           f"written to.")
    record.close()
    runlog.tidy(job.flow)
    code = FAILED if run.code is None else run.code     # it is gone
    _say(f"{run.sentence}\n{log}", code)
    return code


def _afterwards(look: Callable[..., None], job: Job, record: Writer,
                earlier: list[Run]) -> None:
    """The run is over, and that is what counts: nothing in here may end this
    process before it has said so."""
    try:
        look(job, record, record.run(), earlier)
    except Exception:
        record.remark(traceback.format_exc())
        record.remark(record.run().sentence)


def _due(schedule: schedules.Schedule, earlier: list[Run]
         ) -> Optional[datetime]:
    """The time this run is for. None when somebody wanted one in between:
    there has been a run since, or the schedule is newer than that."""
    margin = timedelta(minutes=1)       # clocks are put right now and then
    due = schedules.last_due(schedule.when, datetime.now() + margin)
    if due is None or any(run.started and run.started >= due - margin
                          for run in earlier if run.schedule == schedule.id):
        return None
    with suppress(ValueError):
        if due <= datetime.fromisoformat(schedule.made).replace(tzinfo=None):
            return None
    return due


def _carry_out(job: Job, record: Writer) -> None:
    """Have the flow run, and wait for it. Its record is finished after that."""
    with _for_what_it_prints(record) as printed:
        _run(job, record, printed)
        if not record.works:            # this is all there is to go by
            keys = secrets.spelt(_keys(job))
            _say(secrets.hide_cut(_last_printed(printed, keys), keys), FAILED)


def _for_what_it_prints(record: Writer) -> IO[bytes]:
    """A file for that. It is gone with this process however it ends: what
    other programs print can have keys in it."""
    for folder in [record.path.parent] * record.works + [None]:
        with suppress(OSError):
            return tempfile.TemporaryFile(dir=folder, suffix=runlog.PRINTED)
    return open(os.devnull, "r+b", buffering=0)


def _run(job: Job, record: Writer, printed: IO[bytes]) -> None:
    values = [f"--var={name}={value}" for name, value in job.values.items()]
    try:
        process, let_live = start_tied(
            run_command("run", job.flow, *values, "--record", str(record.path)),
            stdin=subprocess.DEVNULL, stdout=printed, stderr=subprocess.STDOUT,
            cwd=os.path.dirname(job.flow) if job.schedule else None,
            env={**os.environ, BEGAN: datetime.now().isoformat()},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            start_new_session=sys.platform != "win32")
    except (OSError, ValueError) as exc:    # as of a value with a \0 in it
        record.finish(NOT_STARTED, f"flograph could not be started: {exc}")
        return
    ended = ""
    try:
        if not _wait(process, job.limit, record.path):
            ended = (f"It took longer than its time limit of "
                     f"{runlog.span_in_words(job.limit)}%s, and was ended.")
    except KeyboardInterrupt:
        ended = "It was stopped by hand%s."
    stayed = bool(ended) and runlog.is_over(record.path)
    if stayed:
        let_live()
        _end_alone(process, record.run())
    elif ended:
        end_process_tree(process.pid)
        process.wait()
    run = record.run()
    handed = [] if run.code is not None else _handed_over(printed)
    if handed:
        record.take_in(handed)
        run = record.run()
    if run.code is None:
        keys = _keys(job)
        record.hide(keys)
        _finish_for_it(record, run, process.returncode, ended,
                       _last_printed(printed, secrets.spelt(keys)))
        return
    let_live()              # a mail it has opened for somebody stays open
    if stayed:
        record.remark("Something that a step had started did not end, so what "
                      "was left of this run was ended.")
    if stayed or handed:    # how it went is the last line there is
        record.remark(run.sentence)


def _wait(process: subprocess.Popen, limit: float, record: Path) -> bool:
    """Whether it was over within `limit` seconds, 0 for as long as it takes.
    In short waits, so that Ctrl+C is heard, and counted by them: the time a
    PC is asleep is not the flow's.

    One that has said how it went and doesn't end isn't waited for either: a
    thread that a step has left behind keeps it, and with it every run after
    this one."""
    waited = stayed = 0.0
    while (not limit or waited < limit) and stayed < _STAYS:
        step = min(0.5, limit - waited) if limit else 0.5
        try:
            process.wait(step)
            return True
        except subprocess.TimeoutExpired:
            waited += step
            if stayed or runlog.is_over(record):
                stayed += step
    return False


def _end_alone(process: subprocess.Popen, run: Run) -> None:
    """End a run, and nothing that it has started."""
    import psutil
    for pid, _began in run.processes[1:]:
        with suppress(psutil.Error):
            psutil.Process(pid).kill()
    with suppress(subprocess.TimeoutExpired):
        process.wait(10)        # it may only have started that one
    process.kill()
    process.wait()


def _finish_for_it(record: Writer, run: Run, code: int, ended: str,
                   printed: str) -> None:
    """The last lines of a record whose run got no chance to write them."""
    if ended:
        record.finish(FAILED, ended % runlog.stopped_at(run))
        return
    if code == NOT_STARTED and not run.steps:
        # it said why, and stopped there
        record.finish(NOT_STARTED, " ".join(printed.split("\n")).strip()
                      or "Nothing was run.")
        return
    if code == WORKED and not run.at_work():
        record.finish(WORKED, "It ran to the end.")
        return
    record.remark(f"flograph ended with {code & 0xffffffff:#x}."
                  + (" The last it printed:" if printed.strip() else ""))
    record.remark(printed)
    record.finish(FAILED, f"flograph stopped in the middle"
                          f"{runlog.stopped_at(run)}.")


def _handed_over(printed: IO[bytes]) -> list[str]:
    """The lines of its record that a run could not write there, and printed."""
    printed.seek(0)
    lines = iter(lambda: printed.readline(_TAIL_BYTES), b"")
    return [line.decode("utf-8", "replace").rstrip() for line in lines
            if line.startswith(runlog.RECORDED.encode())]


def _as_text(line: bytes, keys: Iterable[str]) -> str:
    """A line that was printed. A program that a step has started may have done
    that in this PC's own letters, of which Windows has two kinds: a key that
    shows in one of them is one."""
    text = line.decode("utf-8", "replace")
    if "\ufffd" in text and sys.platform == "win32":
        for letters in ("oem", "mbcs"):
            other = line.decode(letters, "replace")
            if any(key in other for key in keys):
                return other
    return text


def _last_printed(printed: IO[bytes], keys: Iterable[str]) -> str:
    """The end of what a run printed: from where a crash begins to tell of
    itself, or else the last lines. `keys` are to be found in it."""
    printed.seek(max(0, printed.seek(0, os.SEEK_END) - _TAIL_BYTES))
    text = "\n".join(line for part in printed.read().splitlines()
                     for line in _as_text(part, keys).splitlines()
                     if not line.startswith(runlog.RECORDED))
    crash = [found.start() for found in _CRASH.finditer(text)]
    return (text[crash[-1]:] if crash else
            "\n".join(text.splitlines()[-_TAIL_LINES:]))


# ------------------------------------------- what can be told without opening it

def _project(flow: str) -> dict[str, Any]:
    """The graph as the project file has it, or {}. Not opened as a flow:
    that runs the code of its steps, and this process is to outlive them. What
    is wrong with a file is for the run to say."""
    from flograph.core import container
    try:
        if container.is_bundle(flow):
            with container.BundleReader(flow) as reader:
                text = reader.read_text(container.PROJECT_MEMBER)
        else:
            text = Path(flow).read_text(encoding="utf-8")
        graph = json.loads(text)["graph"]
        return {**graph, "nodes": [
            node for node in graph.get("nodes", ())
            if isinstance(node, dict) and isinstance(node.get("id"), str)]}
    except Exception:
        return {}


def _keys(job: Job) -> frozenset[str]:
    """All that has to be hidden in what this flow says."""
    return secrets.of_a_run(as_saved(job.flow), job.values)


def as_saved(flow: str) -> SimpleNamespace:
    """The steps of this flow and what it has in its secrets file, which is
    all that `flograph.secrets` asks about. Its steps are read, and no line of
    their code is run."""
    from flograph.core import NodeRegistry, dotenv
    from flograph.core.node import NodeInstance
    graph, known, nodes = _project(flow), NodeRegistry(), {}
    known.load_builtins()
    for node in graph.get("nodes", ()):
        with suppress(Exception):
            nodes[node["id"]] = NodeInstance(
                node["id"], _kind_of(node, known), node.get("code"),
                dict(node.get("params") or {}))
    env = dict(os.environ)
    with suppress(Exception):       # it names a file that there can't be
        env = dotenv.environment(dotenv.resolve_path(
            graph.get("env_path"), flow))
    return SimpleNamespace(env=env, nodes=nodes)


def _kind_of(node: dict[str, Any], known):
    """What kind of step this is. Of one that can't be told without running
    it, or that is in a pack, the names of its settings have to do."""
    from flograph.core.node import NodeSpec
    from flograph.core.params import ParamSpec
    from flograph.core.script import NodeScriptError, read_spec
    try:
        return (read_spec(node["code"], node["type"]) if node.get("code")
                else known.get(node["type"]))
    except (KeyError, NodeScriptError):
        return NodeSpec(node["type"], "", "", [], [], [
            ParamSpec(name, "string") for name in node.get("params") or ()],
            node.get("code") or "")


def _say_what_moved(record: Writer, flow: str, earlier: list[Run],
                    version: str) -> None:
    """If flograph is another one than at the last run, that is the first thing
    to know about figures that are."""
    before = next((run.version for run in earlier if run.version), version)
    if before == version:
        return
    from flograph.core import corrections
    record.remark(f"flograph was {before} at the last run and is {version} "
                  f"now.")
    kinds = dict.fromkeys(str(node.get("type")) for node in
                          _project(flow).get("nodes", ()))
    says = [each.says for kind in kinds
            for each in corrections.since(kind, None, before)]
    if says:
        record.remark("Put right since then, in steps that this flow has:")
        for line in dict.fromkeys(says):
            record.remark(f"  - {line}")


def _look_at_promises(job: Job, record: Writer, run: Run,
                      earlier: list[Run]) -> None:
    """A run in which nothing failed, and a step that made something when the
    schedule was saved did not run: that is not a run that worked."""
    if job.schedule is None or run.code != WORKED:
        return
    ran = {step.node_id for step in run.steps if step.outcome == "ran"}
    known = {node_id for node_id, _label in run.not_made}
    there = {node.get("id"): node.get("label")
             for node in _project(job.flow).get("nodes", ())}
    promised = schedules.counts_on(job.schedule, earlier, there)
    missing = [node_id for node_id in dict.fromkeys(
                   [*job.schedule.promised, *there, *sorted(promised)])
               if node_id in promised - ran - known
               and (node_id in there or not _made_by_another(
                    node_id, run, earlier))]
    if not missing:
        return
    labels = {step.node_id: step.label for before in reversed(earlier)
              for step in before.steps}
    labels.update((node_id, label) for node_id, label in there.items()
                  if label)
    not_made = run.not_made + [(node_id, labels.get(node_id) or node_id)
                               for node_id in missing]
    nothing = not run.wrote and ran.isdisjoint(promised)
    record.finish(FAILED if nothing else WORKED,
                  "Nothing was made." if nothing else run.sentence,
                  run.not_reached, not_made)


def _made_by_another(node_id: str, run: Run, earlier: list[Run]) -> bool:
    """Whether what this step wrote the last time was written in this run: it
    was deleted, and another one put in its place."""
    for past in earlier:
        files = {schedules.any_day(file.path) for file in past.wrote
                 if file.node_id == node_id}
        if files:
            return files <= {schedules.any_day(file.path)
                             for file in run.wrote}
    return False


# ------------------------------------------------- the note beside the report

#: One note for all that a step makes in a folder, if more than so many are
#: late: forty beside forty reports would hide them.
_NOTES_EACH = 3
_OF_MANY = "Reports - NOT UPDATED.txt"

_noting = threading.Lock()      # two steps may save at the same moment


def _note_text(reports: list[str]) -> str:
    """A note about these, a line each. One that reads otherwise is taken for
    somebody else's, so words that are changed here leave the notes that lie
    there already where they are."""
    many = len(reports) > 1
    return "\n\n".join([
        "These reports have not been updated." if many else
        "This report has not been updated.", "\n".join(reports),
        f"Ask whoever sends {'them' if many else 'it'} to you.",
        f"This note goes away by itself once the report"
        f"{'s have' if many else ' has'} been made again."]) + "\n"


def _reports_in(note: Path) -> list[str]:
    """What a note says of each report. [] if there is none that flograph has
    written, or somebody has written something in it as well."""
    try:                # an editor may have put a mark at the beginning
        text = note.read_text(encoding="utf-8-sig").strip() + "\n"
    except (OSError, ValueError):
        return []
    parts = text.split("\n\n")
    reports = parts[1].splitlines() if len(parts) > 1 else []
    return reports if reports and text == _note_text(reports) else []


def note_path(report: str | os.PathLike) -> Path:
    """The note that stands beside this report when it could not be made."""
    report = Path(report)
    return report.with_name(f"{report.stem} - NOT UPDATED.txt")


def take_note_away(report: str | os.PathLike) -> None:
    """The report has been made, so what a note says of it no longer holds.
    What it says of others does: a PDF has the note of a web page of the same
    name."""
    report = Path(report)
    for note in (note_path(report), report.with_name(_OF_MANY)):
        _take_out(note, [report])


def _of_others(note: Path, reports: Iterable[Path]) -> list[str]:
    """What a note says of other reports than these."""
    folder = os.path.normcase(note.parent)
    these = tuple(os.path.normcase(f"{report.name} was due on ")
                  for report in reports
                  if os.path.normcase(report.parent) == folder)
    return [said for said in _reports_in(note)
            if not os.path.normcase(said).startswith(these)]


def _take_out(note: Path, reports: Iterable[Path]) -> bool:
    """Leave nothing in a note about these reports, and no note if that was
    all. False if it says something of them still, or its folder can't be
    reached."""
    with _noting, suppress(OSError):
        said, others = _reports_in(note), _of_others(note, reports)
        if others and others != said:
            note.write_text(_note_text(others), encoding="utf-8")
        elif said and not others:
            note.unlink()
    return (note.parent.is_dir()
            and _reports_in(note) == _of_others(note, reports))


def _see_to_notes(job: Job, record: Writer, run: Run, earlier: list[Run]
                  ) -> None:
    """Whoever waits for a report has no flograph and hears of nothing, so a
    report that is old says so itself: in a note beside it, rewritten by every
    run that fails and gone with the first that works. Another flow, or this
    one with other values, may have reports in the same note: what it says of
    those stays."""
    together: dict[tuple[str, Path], dict[Path, str]] = {}
    for report, made in _awaited(job, run, earlier) if job.note else ():
        path = Path(report.path)
        said = _how_old(path, made, run)
        if said:
            together.setdefault((report.node_id, path.parent), {})[path] = said
    late: dict[Path, list[str]] = {}
    for (_step, folder), reports in together.items():
        for path, said in reports.items():
            note = (note_path(path) if len(reports) <= _NOTES_EACH else
                    folder / _OF_MANY)
            if _reports_in(note) or not note.exists():
                late.setdefault(note, []).append(said)
    files = {entry.path for past in (run, *earlier) if _akin(past, run)
             for entry in past.wrote if entry.report}
    if job.schedule:
        files.update(job.schedule.reports.values())
    ours = [*map(Path, files),
            *(path for reports in together.values() for path in reports)]
    for note in _notes_so_far(run, earlier):
        if note not in late and not _take_out(note, ours):
            record.note(str(note), still=True)      # the next run tries again
    for note, reports in late.items():
        try:
            note.write_text(_note_text([*_of_others(note, ours), *reports]),
                            encoding="utf-8")
        except OSError as exc:
            record.remark(f"No note could be put beside the old report: {exc}")
        else:
            record.note(str(note))


def _notes_so_far(run: Run, earlier: list[Run]) -> dict[Path, None]:
    """Those that runs for the same reports have left, since the last good one:
    also a run that was cut off, and one of a schedule that was made anew."""
    notes: dict[Path, None] = {}
    for past in earlier:
        if _akin(past, run):
            notes.update(dict.fromkeys(map(Path, past.notes)))
            if past.outcome in GOOD:
                break
    return notes


def _akin(past: Run, run: Run) -> bool:
    """Whether that run was for the same reports."""
    return past.key == run.key or bool(run.schedule
                                       and past.schedule == run.schedule)


def _awaited(job: Job, run: Run, earlier: list[Run]
             ) -> Iterable[tuple[Entry, Optional[datetime]]]:
    """`(a report, when it was made last)` for each that this run should have
    made and did not: what the last good run made, or, where that one left one
    out as well, the one before. Where no run has made it, somebody may have in
    the window: the schedule knows its file. Not one whose step is no longer
    in the flow: nobody makes that any more."""
    there = {node.get("id") for node in _project(job.flow).get("nodes", ())}
    seen = {_which(report) for report in run.wrote if report.report}
    # a customer that is no longer in the table waits for nothing
    done = {step.node_id for step in run.steps if step.outcome == "ran"}
    late = {_which(row) for row in run.no_report}
    asked = _left_out(run)
    files = job.schedule.reports if job.schedule else {}
    for past in earlier:
        if not past.same_as(run):
            continue
        reports = [report for report in past.wrote if report.report
                   and _which(report) not in seen
                   and (report.node_id in there or not there)
                   and _is_in(asked, _which(report))
                   and (not report.of or report.node_id not in done
                        or _which(report) in late)]
        for report in reports:
            seen.add(_which(report))
            if secrets.count_marks(report.path):    # a folder has the name
                report = replace(report, path=files.get(    # of a secret
                    report.node_id, report.path))
            yield report, past.started
        left = _left_out(past)
        if asked is None:
            asked = left
        elif left is not None:
            asked = ({one for one in asked if _is_in(left, one)}
                     | {one for one in left if _is_in(asked, one)})
        if asked is not None and not asked - seen:
            return
    for node_id, path in files.items():
        report = Entry(node_id, "", path=path, report=True)
        if (_which(report) not in seen and _is_in(asked, _which(report))
                and (node_id in there or not there) and os.path.isfile(path)):
            yield report, None


def _which(report: Entry) -> tuple[str, str]:
    """The step, and the row of its table if it makes a report for each."""
    return report.node_id, report.of


_ALL = "\0"     # of a step: whatever rows it has


def _left_out(run: Run) -> Optional[set[tuple[str, str]]]:
    """The reports that this run did not make. None: any of them."""
    if run.outcome not in GOOD:
        return None
    return {(node_id, _ALL) for node_id, _label in run.not_made} | {
        (step.node_id, _ALL) for step in run.lost
        if runlog.NO_ROWS in step.says} | {
        _which(row) for row in run.no_report}


def _is_in(asked: Optional[set[tuple[str, str]]], one: tuple[str, str]
           ) -> bool:
    return asked is None or one in asked or (one[0], _ALL) in asked


def _how_old(report: Path, made: Optional[datetime], run: Run) -> str:
    """What the note says of one report. "" where there is to be no note: the
    folder is gone, or the report is new after all."""
    if not report.parent.is_dir():
        return ""
    try:
        made = datetime.fromtimestamp(report.stat().st_mtime)
        old = f"The file here is from {runlog.day_in_words(made)}."
    except OSError:
        old = (f"The last one was made on {runlog.day_in_words(made)}."
               if made else "")
    if made and run.started and made >= run.started:
        return ""
    due = run.due or run.started or datetime.now()
    return (f"{report.name} was due on {runlog.moment_in_words(due)} and could "
            f"not be made. {old}").rstrip()


# --------------------------------------------------------------- telling Windows

def _tell_of(job: Job, record: Writer, run: Run, earlier: list[Run]) -> None:
    news = _news(job.name, run, earlier)
    if news is None:
        return
    title, why = news
    why += (" Click to see why." if record.works else
            " There is no log of it: flograph's own folder can't be written "
            "to.")
    record.news(title, why)
    why_not = tell(title, why, record.log if record.works else None)
    if why_not and sys.platform == "win32":
        record.remark(f"Windows showed no notification: {why_not}")


def _news(name: str, run: Run, earlier: list[Run]
          ) -> Optional[tuple[str, str]]:
    """What there is to tell somebody about this run, as a title and a line, or
    None. Every failure is told, that of a few rows of a Run Flow as well; what
    a run that worked leaves out only when it didn't at the last one, or it
    would be the same words every morning. No
    values in it: it is shown on a screen that others can see."""
    not_made = dict(run.not_made)
    in_part = f"{name} was {'only made in part' if run.wrote else 'not made'}"
    if run.outcome not in GOOD:
        if run.failed:
            why = f"{_steps(step.label for step in run.failed)} stopped."
        elif not_made and run.outcome == runlog.NOTHING:
            why = f"Not made: {', '.join(not_made.values())}."
        elif run.code == NOT_STARTED:
            why = "It could not be started."
        elif run.at_work():         # written here: the run itself said nothing
            why = run.sentence
        else:
            why = "It did not do all that it should."
        return in_part, why
    before = next((past for past in earlier if past.same_as(run)
                   and past.outcome in GOOD), None)
    for known in dict(before.not_made) if before else ():
        not_made.pop(known, None)
    if not_made:
        return (f"{name} was only made in part",
                f"Not made: {', '.join(not_made.values())}.")
    rows = dict.fromkeys(step.label for step in run.lost
                         if runlog.ROWS_FAILED in step.says)
    if rows:
        # not the same rows as yesterday, perhaps, and nothing here can tell
        return (f"{name} was only made in part",
                f"Some rows failed in {', '.join(rows)}.")

    def new(entries: Callable[[Run], list[Entry]]) -> list[str]:
        """The steps among these that weren't there at the last good run."""
        known = {step.node_id for step in entries(before)} if before else ()
        return [step.label for step in entries(run)
                if step.node_id not in known]

    none = new(lambda one: [step for step in one.lost
                            if runlog.NO_ROWS in step.says])
    if none:
        return in_part, f"{_steps(none)} had no rows to work on."
    old = new(lambda one: [step for step in one.saved if step.behind])
    if old:
        return (f"{name} has old figures in it",
                f"{_steps(old)} gave a saved result that belongs to other "
                f"settings.")
    lost = new(lambda one: one.lost)
    if lost:
        return (f"{name} left something out",
                f"{_steps(lost)} could not use all that came in.")
    return None


def _steps(labels: Iterable[str]) -> str:
    """The step Total, or: The steps Total, Load orders"""
    labels = list(dict.fromkeys(labels))
    return f"The step{'s' if len(labels) > 1 else ''} {', '.join(labels)}"
