"""`flograph run --unattended` and `--schedule`: the process that sees to the
end of a run (`flograph.unattended`).

It is a real process here, and so is the run it looks after. Most of those are
played by a few lines of Python that write a record the way `flograph run
--record` does, and then do what is to be looked at: end, hang or die. The last
class has real flows. Nothing reaches Windows: FLOGRAPH_SCHEDULER is off, and
what would be shown is looked at as text.
"""
import json
import os
import subprocess
import sys
import textwrap
import time
import types
import xml.etree.ElementTree as ElementTree
from datetime import datetime, timedelta
from pathlib import Path

import psutil
import pytest

from flograph import (cli, notifications, processes, schedules, secrets,
                      unattended)
from flograph.core import Graph, NodeRegistry, corrections, serialization
from flograph.core.graph import Page
from flograph.engine import runlog
from flograph.engine.report_export import put_in_place
from flograph.engine.runlog import Writer
from flograph.schedules import When
from flograph.version import running_version

KEY = "sk-demo-7fQ2xLr9TzK4mWv8Yb3N"

#: The process under test, with a play in place of the run
OUTSIDE = """
import sys
from flograph import unattended
play = sys.argv.pop(1)
unattended.run_command = lambda *args: [sys.executable, play, *args]
{change}
sys.exit(unattended.main(sys.argv[1:]))
"""

PLAY = """
import os, subprocess, sys, time
from pathlib import Path
from flograph.engine.runlog import Writer
flow = sys.argv[2]
record = Writer(sys.argv[sys.argv.index("--record") + 1])
values = dict(arg[6:].split("=", 1) for arg in sys.argv if arg[:6] == "--var=")
here = Path(flow).parent
def step(node_id, label, outcome="ran"):
    record.begins(node_id, label)
    record.ends(node_id, label, outcome, 0.1)
"""

#: In place of the time limit, so that no test hangs on how fast a PC is: it
#: is over as soon as the play has got as far as it should.
AT_ONCE = """
import time
from pathlib import Path
def _wait(process, limit, record):
    while not Path(sys.argv[1]).with_name("ready").exists():
        time.sleep(0.02)
    return False
unattended._wait = _wait
"""


#: The same for a real run: once the step Total has begun.
UNTIL_TOTAL = """
import time
from flograph.engine import runlog
def _wait(process, limit, record):
    while process.poll() is None:
        run = runlog.last(sys.argv[1])
        if run and [step.label for step in run.at_work()] == ["Total"]:
            return False
        time.sleep(0.05)
    return True
unattended._wait = _wait
"""


class Stage:
    def __init__(self, folder):
        folder.mkdir(exist_ok=True)
        self.folder = folder
        self.flow = folder / "Weekly sales.flograph"
        self.flow.write_text('{"graph": {"nodes": []}}', encoding="utf-8")
        self.user = folder / "user"
        self.env = {**os.environ, "FLOGRAPH_USER_DIR": str(self.user),
                    "FLOGRAPH_SCHEDULER": "off"}

    def start(self, play, *args, change="", outside=OUTSIDE, cwd=None, **env):
        script = self.folder / f"play{len(list(self.folder.glob('*.py')))}.py"
        script.write_text(PLAY + textwrap.dedent(play), encoding="utf-8")
        return subprocess.Popen(
            [sys.executable, "-c", outside.format(change=change), str(script),
             *(args or (str(self.flow), "--unattended"))],
            env={**self.env, **env}, stdout=subprocess.PIPE, cwd=cwd,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            errors="replace")

    def run(self, play, *args, **rest):
        process = self.start(play, *args, **rest)
        self.out, self.err = process.communicate()
        self.code = process.returncode
        return self.last()

    def last(self):
        return runlog.last(self.flow)

    def log(self):
        return self.last().log.read_text(encoding="utf-8")

    def schedule(self, **rest):
        """One that was due a minute ago, or whenever `at` says."""
        at = rest.pop("at", datetime.now() - timedelta(minutes=1))
        computer = rest.pop("computer", schedules.this_computer())
        made = schedules.new(self.flow, When("daily", at.hour, at.minute),
                             **rest)
        made.computer = computer
        return str(schedules.save(made, datetime.now() - timedelta(days=9)))

    def notes(self):
        return sorted(path.name for path in self.folder.rglob("* - NOT UPD*"))


@pytest.fixture
def stage(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOGRAPH_USER_DIR", str(tmp_path / "user"))
    return Stage(tmp_path)


def wait_for(there):
    end = time.monotonic() + 120        # only so that a failure ends as well
    while not there():
        assert time.monotonic() < end, "it never came"
        time.sleep(0.02)


# ------------------------------------------------------------------- it ends

def test_a_run_that_works(stage):
    run = stage.run("""
        step("a", "Total")
        print("printed")
        record.finish(0, "1 of 1 steps done, for " + values["region"])
        """, str(stage.flow), "--var", "region=South=East", "--unattended")
    assert stage.code == 0 and run.outcome == "worked"
    assert run.sentence == "1 of 1 steps done, for South=East"
    assert run.by == "command" and run.version == running_version("unknown")
    assert run.values == {"region": "South=East"} and not run.limit_minutes
    assert run.sentence in stage.out and str(run.log) in stage.out
    assert stage.err == "" and run.news == ("", "")
    names = {p.suffix for p in runlog.folder(stage.flow).iterdir()}
    assert names == {".jsonl", ".log", ".lock"}


def test_a_crash_after_the_end_is_not_a_failure(stage):
    run = stage.run('record.finish(0, "Done."); os._exit(77)')
    assert stage.code == 0 and run.outcome == "worked"


#: Steps that have a password typed into them, or as good as: with settings in
#: their own code, with some that only code can tell, of a kind that nothing
#: here knows, and one of flograph's own. None of that code may be run.
PASSWORDS = {
    "type": ("flograph.scripting.python_script", """
raise SystemExit("this must not be run")
NODE = {"label": "Load", "category": "Test", "version": "1.0", "inputs": [],
        "outputs": []}
PARAMS = [{"name": "way_in", "type": "password", "default": ""}]
def run(ctx): pass
""", {"way_in": "typed-Kettle-73q"}),
    "worked out": ("flograph.scripting.python_script", """
PARAMS = [dict(name="password", type="string")]
def run(ctx): pass
""", {"password": "worked-Kettle-73q"}),
    "pack": ("pack.shop.orders", None, {"api_token": "packed-Kettle-73q"}),
    "own": ("flograph.connect.http_request", None,
            {"auth_header_value": "header-Kettle-73q"}),
}


def test_a_run_that_dies(stage):
    """What was printed last goes into the log, without the keys in it."""
    stage.user.mkdir()
    (stage.user / ".env").write_text("SHOP_PASSWORD=correct-horse-battery\n")
    stage.flow.write_text(json.dumps({"graph": {"nodes": [7, *(
        {"id": name, "type": kind, "code": code, "params": params}
        for name, (kind, code, params) in PASSWORDS.items())]}}))
    typed = " ".join(value for _kind, _code, params in PASSWORDS.values()
                     for value in params.values())
    run = stage.run(f"""
        step("a", "Read sales")
        record.begins("b", "Load orders")
        print("early words"); print("Traceback (most recent call last):")
        print("  of another day")
        print("Fatal Python error: Aborted correct-horse-battery {KEY}")
        print("{typed}", values["db_password"])
        sys.stdout.flush()
        os._exit(7)
        """, str(stage.flow), "--unattended",
        "--var=db_password=given-Kettle-73q")
    assert stage.code == 1 and run.outcome == "failed"
    assert run.sentence == "flograph stopped in the middle, at [Load orders]."
    assert run.news == (
        "Weekly sales was not made", "flograph stopped in the middle, at "
        "[Load orders]. Click to see why.")
    log = stage.log()
    assert "flograph ended with 0x7" in log and "Fatal Python error" in log
    assert "of another day" not in log
    assert KEY not in log and "correct-horse" not in log
    assert "Kettle" not in log and log.count("<hidden") == 8
    assert log.splitlines()[-1].endswith(run.sentence)
    assert not list(runlog.folder(stage.flow).glob("*.out"))


def test_a_password_by_another_name(stage):
    """The first lines of the log have the values, before the flow is opened."""
    stage.user.mkdir()
    (stage.user / ".env").write_text("SHOP_PASSWORD=correct-horse-battery\n")
    stage.flow.write_text(json.dumps({"graph": {"nodes": [
        {"id": "a", "type": "flograph.connect.http_request", "params": {
            "auth_pass": "${login}", "auth_user": "${word}",
            "auth_header_value": "${word}",
            "url": "https://x.test/?api_key=${say}"}}]}}))
    given = {"login": "given-Kettle-73q", "say": "asked-Kettle-73q",
             "note": "correct-horse-battery", "region": "North",
             "word": "invoices"}
    run = stage.run('record.finish(0, "Done.")', str(stage.flow),
                    "--unattended", *(f"--var={name}={value}"
                                      for name, value in given.items()))
    assert stage.code == 0 and run.key == runlog.key(given)
    there = stage.log() + run.path.read_text(encoding="utf-8")
    assert "Kettle" not in there and "correct-horse" not in there
    assert "With login = <hidden" in there and "With region = North" in there


@pytest.mark.parametrize("nodes", ["null", "7", '{"a": 1}'])
def test_values_for_a_project_that_is_damaged(stage, nodes):
    stage.flow.write_text(f'{{"graph": {{"nodes": {nodes}, "env_path": 5}}}}')
    run = stage.run('record.finish(2, "It is damaged.")', str(stage.flow),
                    "--unattended", "--var=region=North")
    assert stage.code == 2 and run.values == {"region": "North"}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows has two of its own")
@pytest.mark.parametrize("letters", ["oem", "mbcs", "utf-8"])
def test_a_password_in_the_letters_of_this_pc(stage, letters):
    """A program that a step has started prints as Windows does."""
    word = "Gr\u00fcn-K\u00e4se-88x"
    stage.user.mkdir()
    (stage.user / ".env").write_text(f"SHOP_PASSWORD={word}\n",
                                     encoding="utf-8")
    stage.run(f"""
        record.begins("a", "Load")
        sys.stdout.buffer.write({ascii("login " + word)}.encode("{letters}"))
        sys.stdout.buffer.write(b"\\nnot a letter: \\xff\\n")
        sys.stdout.flush()
        os._exit(7)
        """)
    log = stage.log()
    assert "login <hidden" in log and "88x" not in log
    assert "not a letter: " in log


def test_where_it_runs(stage):
    """A schedule's beside the project: nobody has started that anywhere."""
    says = "record.finish(0, os.getcwd())"
    elsewhere = stage.folder / "elsewhere"
    elsewhere.mkdir()
    run = stage.run(says, "--schedule", stage.schedule(), cwd=elsewhere)
    assert Path(run.sentence) == stage.folder
    run = stage.run(says, cwd=elsewhere)
    assert Path(run.sentence) == elsewhere


def test_flographs_folder_can_be_named_from_where_one_stands(stage):
    path = stage.schedule()
    stage.run('record.finish(0, "Done.")', "--schedule",
              os.path.relpath(path, stage.folder), cwd=stage.folder,
              FLOGRAPH_USER_DIR="user")
    assert stage.last().sentence == "Done."


def test_it_is_told_when_it_began(stage):
    """For the date in the name of a report, which may be made after midnight."""
    run = stage.run("""
        from flograph.core import clock
        time.sleep(0.1)
        record.finish(0, clock.run_began().isoformat())
        """)
    began = datetime.fromisoformat(run.sentence)
    assert run.started <= began + timedelta(milliseconds=1)
    assert began < datetime.now() - timedelta(seconds=0.1)


STAYS = """
        import threading
        child = subprocess.Popen([sys.executable, "-c",
                                  "import time; time.sleep(600)"],
                                 stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        (here / "pids").write_text(f"{child.pid} {os.getpid()}")
        record.finish(0, "Done.")
        threading.Thread(target=time.sleep, args=(600,)).start()
        """


def test_a_thread_that_does_not_end_keeps_no_run(stage):
    """The next one would be refused: this flow is running already."""
    run = stage.run(STAYS, change="unattended._STAYS = 1")
    child, *itself = those(stage)
    try:
        assert stage.code == 0 and run.outcome == "worked" and not itself
        assert child.is_running()       # a mail it has opened, say
        said = stage.log().splitlines()
        assert "did not end" in said[-2] and said[-1].endswith("Done.")
        stage.run('record.finish(0, "Again.")')
        assert stage.code == 0
    finally:
        processes.end_process_tree(child.pid)


def test_a_run_that_is_refused(stage):
    run = stage.run("""
        print("no variable named regoin in this project")
        sys.exit(2)
        """)
    assert stage.code == 2 and run.code == 2 and run.outcome == "failed"
    assert run.sentence == "no variable named regoin in this project"
    assert run.news[1] == "It could not be started. Click to see why."


def test_a_value_that_no_program_can_be_given(stage):
    """Nobody can type that: the schedule's file is damaged."""
    run = stage.run("", "--schedule", stage.schedule(values={"region": "a\0b"}))
    assert stage.code == 2 and "could not be started: " in run.sentence


def test_a_flow_that_is_gone(stage):
    stage.flow.unlink()
    run = stage.run("")
    assert stage.code == 2 and "There is no such file" in run.sentence
    assert "There is no such file" in stage.err


CHILD = f"""
        record.begins("b", "Load orders")
        print("{KEY}", flush=True)
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys, time; "
             "open(sys.argv[1], 'w').close(); time.sleep(600)",
             str(here / "up")])
        while not (here / "up").exists():
            time.sleep(0.02)
        (here / "pids").write_text(f"{{os.getpid()}} {{child.pid}}")
        (here / "ready").touch()
        time.sleep(600)
        """


def those(stage):
    """The run and what it started, while they live."""
    found = []
    for pid in (stage.folder / "pids").read_text().split():
        try:
            found.append(psutil.Process(int(pid)))
        except psutil.NoSuchProcess:
            pass
    return found


def test_the_time_limit_ends_it_with_all_it_started(stage):
    run = stage.run(CHILD, str(stage.flow), "--timeout", "1h30m",
                    change=AT_ONCE)
    assert stage.code == 1 and run.outcome == "failed"
    assert run.sentence == ("It took longer than its time limit of 1 hour 30 "
                            "minutes, at [Load orders], and was ended.")
    assert run.limit_minutes == 90
    assert "ended if it takes longer than 1 hour 30 minutes" in stage.log()
    assert psutil.wait_procs(those(stage), timeout=60)[1] == []


def test_the_wait_itself(tmp_path, monkeypatch):
    record = Writer(tmp_path / "x.jsonl")
    quick = subprocess.Popen([sys.executable, "-c", ""])
    assert unattended._wait(quick, 0, record.path)
    slow = subprocess.Popen([sys.executable, "-c",
                             "import time; time.sleep(600)"])
    try:
        assert not unattended._wait(slow, 0.2, record.path)
        record.finish(0, "Done.")
        record.close()
        monkeypatch.setattr(unattended, "_STAYS", 1)
        assert not unattended._wait(slow, 0, record.path)
    finally:
        processes.end_process_tree(slow.pid)
        slow.wait()


#: A PC so busy that the run has got as far as it can before the one that
#: started it does anything else. A run that waits for that is not kept long.
SLOW_TO_WATCH = """
import subprocess, time
from pathlib import Path
start = subprocess.Popen.__init__
def slow(self, *args, **options):
    start(self, *args, **options)
    end = time.monotonic() + 5
    while (not Path(sys.argv[1]).with_name("ready").exists()
           and time.monotonic() < end):
        time.sleep(0.02)
subprocess.Popen.__init__ = slow
"""


@pytest.mark.skipif(sys.platform != "win32",
                    reason="Task Scheduler's End and its job are Windows' own")
@pytest.mark.skipif("WindowsApps" in getattr(sys, "_base_executable", ""),
                    reason="Windows lets no job of ours have a program from "
                           "the Microsoft Store (flograph issue #249)")
@pytest.mark.parametrize("change", ["", SLOW_TO_WATCH], ids=["", "busy"])
def test_ending_the_one_that_watches_ends_the_run(stage, change):
    process = stage.start(CHILD, change=change)
    try:
        wait_for((stage.folder / "ready").exists)
        alive = those(stage)
        assert len(alive) == 2 and stage.last().outcome == "running"
        # A venv's python.exe starts the real one and is itself no more than
        # that. What Windows ends is the first; it takes the second with it.
        process.kill()
        assert psutil.wait_procs(alive, timeout=60)[1] == []
    finally:
        processes.end_process_tree(process.pid)
        process.communicate()
    wait_for(lambda: stage.last().outcome != "running")
    run = stage.last()
    assert run.outcome == "stopped" and "at [Load orders]" in run.sentence
    # what it had printed goes with it: that may have had a key in it
    wait_for(lambda: not list(runlog.folder(stage.flow).glob("*.out")))


@pytest.mark.skipif(sys.platform != "win32", reason="a job is Windows' own")
def test_what_a_run_opened_for_somebody_stays_open(stage):
    """A mail that Draft Emails has opened, say."""
    stage.run("""
        child = subprocess.Popen([sys.executable, "-c",
                                  "import time; time.sleep(600)"],
                                 stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        (here / "pids").write_text(str(child.pid))
        record.finish(0, "Done.")
        """)
    (child,) = those(stage)
    assert child.is_running()
    processes.end_process_tree(child.pid)


@pytest.mark.skipif(sys.platform == "win32",
                    reason="Windows asks no process to end")
def test_a_signal_to_the_one_that_watches_ends_the_run(stage):
    process = stage.start(CHILD)
    wait_for((stage.folder / "ready").exists)
    alive = those(stage)
    process.terminate()
    process.communicate()
    assert stage.last().sentence == "It was stopped by hand, at [Load orders]."
    assert psutil.wait_procs(alive, timeout=60)[1] == []


# ------------------------------------------------------------ one at a time

def test_a_second_one_is_refused_and_another_value_is_not(stage):
    wait = """
        (here / f"ready-{values.get('region')}").touch()
        while not (here / "go").exists(): time.sleep(0.02)
        record.finish(0, "Done.")
        """
    first = stage.start(wait)
    try:
        wait_for((stage.folder / "ready-None").exists)
        stage.run("record.finish(0, 'never')")
        assert stage.code == 2
        since = runlog.last(stage.flow).started
        assert stage.err.strip() == (f"This flow is running already, since "
                                     f"{since:%H:%M}.")
        assert len(runlog.runs(stage.flow)) == 1
        other = stage.start(wait, str(stage.flow), "--var", "region=South",
                            "--unattended")
        wait_for((stage.folder / "ready-South").exists)
    finally:
        (stage.folder / "go").touch()
    assert first.communicate() and other.communicate()
    assert (first.returncode, other.returncode) == (0, 0)
    stage.run("record.finish(0, 'Again.')")
    assert stage.code == 0


# --------------------------------------------------------------- a schedule

class TestASchedule:
    def test_it_says_what_to_run(self, stage):
        path = stage.schedule(values={"region": "South"}, limit_minutes=30)
        run = stage.run('record.finish(0, "For " + values["region"])',
                        "--schedule", path)
        assert stage.code == 0 and run.sentence == "For South"
        assert run.schedule == Path(path).stem and run.by == "schedule"
        assert run.limit_minutes == 30
        assert run.due is not None and run.due <= run.started
        # one that somebody wanted afterwards is not that one again
        run = stage.run('record.finish(0, "Done.")', "--schedule", path)
        assert run.due is None and run.by == "hand"
        assert "Started by hand on" in stage.log()

    def test_its_own_user_folder(self, stage, tmp_path):
        path = stage.schedule()
        stage.run('record.finish(0, "Done.")', "--schedule", path,
                  FLOGRAPH_USER_DIR=str(tmp_path / "another"))
        assert stage.last().sentence == "Done."
        assert not (tmp_path / "another").exists()

    @pytest.mark.parametrize("change, says", [
        (dict(paused=True), "paused"), (dict(computer="ELSEWHERE"), "another")])
    def test_not_now(self, stage, change, says):
        stage.run("record.finish(0, 'never')", "--schedule",
                  stage.schedule(**change))
        assert stage.code == 2 and says in stage.err
        assert stage.last() is None

    def test_a_pc_that_has_another_name_now(self, stage, monkeypatch):
        """Its tasks go on, and nobody would know that nothing runs."""
        told = []
        monkeypatch.setattr(unattended, "tell", lambda *said: told.append(said))
        path = stage.schedule(computer="OLD-NAME")
        assert unattended.main(["--schedule", path]) == 2
        assert told == [(
            "Weekly sales was not run", "Its schedule was made on OLD-NAME, and "
            "this PC has another name. Open Schedule in flograph. If it isn't "
            "in the Run menu, turn schedules on in the settings.")]
        assert stage.last() is None
        assert unattended.main(["--schedule", str(path) + "x"]) == 2
        assert told.pop() == (
            "A scheduled flow was not run", "Its schedule can't be read. Open "
            "Schedule in flograph. If it isn't in the Run menu, turn schedules "
            "on in the settings.")
        path = stage.schedule(computer="OLD-NAME", paused=True)
        assert unattended.main(["--schedule", path]) == 2 and len(told) == 1

    def test_one_that_cant_be_read(self, stage, tmp_path):
        stage.run("", "--schedule", str(stage.user / "schedules" / "x.json"))
        assert stage.code == 2 and "There is no schedule at" in stage.err

    def test_a_promise_that_is_not_kept(self, stage):
        """The step was switched off since, and flograph run ends with 0."""
        path = stage.schedule(promised=["s", "t"])
        stage.flow.write_text('{"graph": {"nodes": [{"id": "s"}, {"id": "t"}]}}')
        good = """
            step("s", "Save sales"); step("t", "Save totals")
            record.wrote("s", "Save sales", str(here / "a.csv"))
            record.finish(0, "Done.")
            """
        assert stage.run(good, "--schedule", path).outcome == "worked"
        half = 'step("s", "Save sales"); record.finish(0, "Done.")'
        run = stage.run(half, "--schedule", path)
        assert stage.code == 0 and run.outcome == "amber"
        assert run.not_made == [("t", "Save totals")]
        assert run.news == ("Weekly sales was only made in part",
                            "Not made: Save totals. Click to see why.")
        assert stage.run(half, "--schedule", path).news == ("", "")
        run = stage.run('step("x", "Total"); record.finish(0, "Done.")',
                        "--schedule", path)
        assert stage.code == 1 and run.outcome == "nothing"
        assert run.news[1] == ("Not made: Save sales, Save totals. Click to "
                               "see why.")

    def saves(self, stage, node_id, file):
        """The flow as it is now, with this one step in it, is run."""
        stage.flow.write_text(json.dumps({"graph": {"nodes": [
            {"id": node_id, "type": "x", "label": "Save sales"}]}}))
        return stage.run(f"""
            step("{node_id}", "Save sales")
            record.wrote("{node_id}", "Save sales", str(here / "{file}"))
            record.finish(0, "Done.")
            """, "--schedule", self.path)

    def test_a_step_that_was_deleted_and_put_back(self, stage):
        """Its report has been made, whatever the schedule knows it as."""
        self.path = stage.schedule(promised=["s"])
        assert self.saves(stage, "s", "a.csv").outcome == "worked"
        assert self.saves(stage, "t", "a.csv").outcome == "worked"

    def test_a_step_that_is_gone_is_told_of_once(self, stage):
        self.path = stage.schedule(promised=["s"])
        self.saves(stage, "s", "a.csv")
        run = self.saves(stage, "t", "b.csv")
        assert run.not_made == [("s", "Save sales")]
        assert run.news[0] == "Weekly sales was only made in part"
        assert self.saves(stage, "t", "b.csv").outcome == "worked"

    def test_one_with_the_date_in_its_name(self, stage):
        self.path = stage.schedule(promised=["s"])
        self.saves(stage, "s", "Sales 2026-12-19.csv")
        # another file is another file
        assert self.saves(stage, "t", "Totals 2026-12-26.csv"
                          ).not_made == [("s", "Save sales")]
        assert self.saves(stage, "u", "Totals 2026-12-27.csv"
                          ).outcome == "worked"

    def test_a_project_nobody_would_write_like_this(self, stage):
        stage.flow.write_text('{"graph": {"nodes": [7, {"id": []}]}}')
        path = stage.schedule(promised=["s"], reports={"s": "x"})
        for code, says in ((0, "Done."), (1, "1 step failed.")):
            stage.run(f'record.finish({code}, "{says}")', "--schedule", path)
            assert stage.code == code and says in stage.log().splitlines()[-1]


#: `flograph run` with a module of its own missing, as when an update is half
#: done, and with what Windows would be told on the output.
HALF_THERE = """
import sys
class Gone:
    def find_spec(self, name, path=None, target=None):
        if name in sys.argv[1].split(","):
            raise ModuleNotFoundError(f"No module named {{name!r}}")
sys.meta_path.insert(0, Gone())
from flograph import cli
if "{told}":
    from flograph import notifications
    notifications.tell = lambda *said: print(*said, sep="|")
sys.exit(cli.main(["run", *sys.argv[2:]]))
"""


class TestFlographItselfCannotStart:
    def start(self, stage, *args, gone="flograph.schedules", told="yes"):
        return subprocess.run(
            [sys.executable, "-c", HALF_THERE.format(told=told), gone, *args],
            env=stage.env, capture_output=True, text=True, encoding="utf-8")

    @pytest.mark.parametrize("gone", [
        "flograph.schedules", "flograph.secrets", "flograph.engine.runlog",
        "flograph.paths", "psutil"])
    def test_half_of_an_update(self, stage, gone):
        """Windows starts it without anywhere to print to."""
        path = stage.schedule()
        done = self.start(stage, "--schedule", path, gone=gone)
        assert done.returncode == 1, done.stderr
        file = stage.user / "runs" / "last-start.txt"
        said = file.read_text(encoding="utf-8")
        assert "Traceback" in said and f"No module named {gone!r}" in said
        assert "Weekly sales was not made" in said
        assert done.stdout.strip() == (
            f"Weekly sales was not made|flograph itself could not start, or "
            f"stopped. Click to see why.|{file}")
        assert "Traceback" in done.stderr       # for one at a prompt

    def test_without_a_schedule_it_is_as_it_was(self, stage):
        done = self.start(stage, str(stage.flow), "--unattended")
        assert done.returncode == 1 and "Traceback" in done.stderr
        assert done.stdout == "" and not (stage.user / "runs").exists()

    def test_what_nobody_expected(self, stage, monkeypatch, capsys):
        def trips(_argv):
            raise ZeroDivisionError(f"with {KEY}")
        monkeypatch.setattr(unattended, "main", trips)
        path = str(stage.user / "schedules" / "00000000.json")   # not there
        assert cli.main(["run", f"--schedule={path}"]) == 1
        file = stage.user / "runs" / "last-start.txt"
        said = file.read_text(encoding="utf-8")
        assert "ZeroDivisionError" in said and KEY not in said
        assert "A scheduled flow was not made" in said
        assert KEY not in capsys.readouterr().err
        with pytest.raises(ZeroDivisionError):
            cli.main(["run", "a.flograph", "--unattended"])

    def test_with_nowhere_to_write_it(self, stage, monkeypatch):
        def trips(_argv):
            raise ZeroDivisionError
        monkeypatch.setattr(unattended, "main", trips)
        monkeypatch.setattr(sys, "stderr", None)
        path = stage.schedule()
        (stage.user / "runs").write_text("a file where the folder should be")
        assert cli.main(["run", "--schedule", path]) == 1


def test_what_an_update_put_right_is_in_the_log(stage):
    known = corrections.CORRECTIONS[0]
    stage.flow.write_text(json.dumps({"graph": {"nodes": [
        {"id": "a", "type": known.type_id, "label": None}]}}))
    writer = Writer(runlog.folder(stage.flow) / "00001-20200101-070000-1.jsonl")
    writer.start(stage.flow, "0.1.2", "command")
    writer.finish(0, "Done.")
    writer.close()
    stage.run('record.finish(0, "Done.")')
    log = stage.log()
    assert f"flograph was 0.1.2 at the last run and is " in log
    assert known.says in log
    stage.run('record.finish(0, "Done.")')
    assert "at the last run and is" not in stage.log()


# --------------------------------------------------- the note beside a report

REPORT = """
    report = here / "out" / f"{values['name']}.pdf"
    report.write_text("a report")
    step("s", "Save weekly sales")
    record.wrote("s", "Save weekly sales", str(report), report=True)
    record.wrote("c", "Write CSV", str(here / "out" / "rows.csv"))
    record.finish(0, "Done.")
    """
FAILS = """
    record.failed("a", "Total", "could not read 1,204.50 of customer Smith")
    record.finish(1, "1 step failed.", 1)
    """


class TestTheNote:
    @pytest.fixture(autouse=True)
    def out(self, stage):
        (stage.folder / "out").mkdir()
        self.path = stage.schedule(values={"name": "Sales 19-12"})

    def run(self, stage, play, **change):
        """The schedule goes on, whatever has changed in it."""
        if change:
            schedule = schedules.load(self.path)
            for name, value in change.items():
                setattr(schedule, name, value)
            schedules.save(schedule)
        return stage.run(play, "--schedule", self.path)

    def test_put_rewritten_and_taken_away(self, stage):
        self.run(stage, REPORT)
        assert stage.notes() == []
        report = stage.folder / "out" / "Sales 19-12.pdf"
        old = datetime(2026, 12, 19, 7).timestamp()
        os.utime(report, (old, old))
        run = self.run(stage, FAILS)
        assert stage.notes() == ["Sales 19-12 - NOT UPDATED.txt"]
        note = unattended.note_path(report)
        assert run.notes == [str(note)]
        assert stage.log().splitlines()[-1].endswith("1 step failed.")
        text = note.read_text(encoding="utf-8")
        assert text.startswith("This report has not been updated.\n")
        assert "The file here is from 19 December 2026." in text
        assert f"was due on {runlog.moment_in_words(run.started)}" in text
        assert "Smith" not in text and str(stage.folder) not in text
        assert report.read_text() == "a report"

        note.write_text(text.replace("The file here is", "It was"),
                        encoding="utf-8")
        self.run(stage, FAILS)
        assert note.read_text(encoding="utf-8").count("The file here is") == 1
        assert len(stage.notes()) == 1
        self.run(stage, REPORT)
        assert stage.notes() == [] and stage.last().notes == []

    def test_a_name_with_the_date_in_it(self, stage):
        """The next report has another name, and the note goes all the same."""
        self.run(stage, REPORT)
        self.run(stage, FAILS)
        assert stage.notes() == ["Sales 19-12 - NOT UPDATED.txt"]
        self.run(stage, REPORT.replace("values['name']", "'Sales 26-12'"))
        assert stage.notes() == []

    @pytest.mark.parametrize("between", ["cut off", "made anew"])
    def test_that_and_a_run_in_between(self, stage, between):
        """One that was ended from outside has no note in its record, and a
        schedule that was made anew has no runs of its own."""
        self.run(stage, REPORT)
        self.run(stage, FAILS)
        if between == "cut off":
            schedule = schedules.load(self.path)
            record = Writer(runlog.new_path(stage.flow))
            record.start(stage.flow, "1", "schedule", schedule.id,
                         schedule.values)
            record.close()
            record.path.write_text(record.path.read_text().replace(
                f'"pid": {os.getpid()}', '"pid": 999999999'))
        else:
            self.path = stage.schedule(values={"name": "Sales 19-12"})
        self.run(stage, REPORT.replace("values['name']", "'Sales 26-12'"))
        assert stage.notes() == []

    def in_the_flow(self, stage, *ids):
        stage.flow.write_text(json.dumps({"graph": {"nodes": [
            {"id": id, "type": "x"} for id in ids]}}))

    def test_a_first_run_that_fails(self, stage):
        """The report was made in the window. Which file that is, the schedule
        has from there."""
        report = stage.folder / "out" / "Weekly.pdf"
        reports = {"s": str(report), "gone": str(report.with_name("a.pdf")),
                   "none": str(report.with_name("b.pdf"))}
        report.write_text("a report")
        report.with_name("a.pdf").write_text("of a step that was deleted")
        old = datetime(2026, 12, 19, 7).timestamp()
        os.utime(report, (old, old))
        self.in_the_flow(stage, "s", "none")
        run = self.run(stage, FAILS, reports=reports)
        assert stage.notes() == ["Weekly - NOT UPDATED.txt"]
        assert "The file here is from 19 December 2026." in Path(
            run.notes[0]).read_text(encoding="utf-8")
        # the step ran, and saved it under another name
        self.run(stage, REPORT.replace('record.finish(0, "Done.")',
                                       FAILS.strip()))
        assert stage.notes() == []

    def test_a_step_that_was_deleted(self, stage):
        """Nobody makes its report any more, so nothing is late."""
        self.in_the_flow(stage, "s")
        self.run(stage, REPORT)
        self.run(stage, FAILS)
        assert stage.notes() == ["Sales 19-12 - NOT UPDATED.txt"]
        self.in_the_flow(stage, "t")
        self.run(stage, FAILS)
        assert stage.notes() == []

    def test_a_folder_that_is_called_what_a_password_is(self, stage):
        """The record has a mark in its place, and no file is there."""
        (stage.folder / "out").rename(stage.folder / "Kettle-73q-FAKE")
        play = REPORT.replace('here / "out"', 'here / "Kettle-73q-FAKE"')
        self.in_the_flow(stage, "s")
        run = self.run(stage, 'record.hide(["Kettle-73q-FAKE"])\n'
                       + textwrap.dedent(play), reports={
            "s": str(stage.folder / "Kettle-73q-FAKE" / "Sales 19-12.pdf")})
        assert "<hidden" in run.wrote[0].path
        self.run(stage, FAILS)
        assert stage.notes() == ["Sales 19-12 - NOT UPDATED.txt"]

    def test_the_project_cant_even_be_opened(self, stage):
        self.run(stage, REPORT)
        stage.flow.unlink()
        self.run(stage, REPORT)
        assert stage.notes() == ["Sales 19-12 - NOT UPDATED.txt"]

    def test_the_report_was_made_before_it_failed(self, stage):
        self.run(stage, REPORT)
        self.run(stage, REPORT.replace('record.finish(0, "Done.")', FAILS.strip()))
        assert stage.code == 1 and stage.notes() == []

    def test_a_file_that_is_not_ours_is_left_alone(self, stage):
        self.run(stage, REPORT)
        note = stage.folder / "out" / "Sales 19-12 - NOT UPDATED.txt"
        note.write_text("my own words")
        self.run(stage, FAILS)
        self.run(stage, REPORT)
        assert note.read_text() == "my own words"

    def test_what_somebody_wrote_into_it_is_left_alone(self, stage):
        self.run(stage, REPORT)
        self.run(stage, FAILS)
        note = stage.folder / "out" / "Sales 19-12 - NOT UPDATED.txt"
        text = note.read_text(encoding="utf-8")
        for added in (text + "I have asked them. Bob\n",
                      text.replace("Ask whoever", "Bob: no. Ask whoever")):
            note.write_text(added, encoding="utf-8")
            self.run(stage, FAILS)
            self.run(stage, REPORT)
            assert note.read_text(encoding="utf-8") == added

    def test_one_that_an_editor_has_saved_again(self, stage):
        self.run(stage, REPORT)
        self.run(stage, FAILS)
        note = stage.folder / "out" / "Sales 19-12 - NOT UPDATED.txt"
        note.write_bytes(b"\xef\xbb\xbf" + note.read_text().replace(
            "\n", "\r\n").encode())
        self.run(stage, REPORT)
        assert stage.notes() == []

    def test_a_folder_that_is_gone_stays_gone(self, stage):
        self.run(stage, REPORT)
        (stage.folder / "out").rename(stage.folder / "moved")
        run = self.run(stage, FAILS)
        assert not (stage.folder / "out").exists() and run.notes == []

    def test_a_note_out_of_reach_is_tried_again(self, stage):
        self.run(stage, REPORT)
        self.run(stage, FAILS)
        (stage.folder / "out").rename(stage.folder / "away")
        self.run(stage, 'record.finish(0, "Done.")')
        (stage.folder / "away").rename(stage.folder / "out")
        assert len(stage.notes()) == 1
        self.run(stage, REPORT)
        assert stage.notes() == []

    def test_left_out_is_not_made(self, stage):
        """It worked, and the report is as old as if it hadn't."""
        self.run(stage, REPORT)
        left = """record.finish(0, "Done.", 0, [("s", "Save weekly sales")])"""
        for _day in range(2):
            self.run(stage, left)
            assert len(stage.notes()) == 1
        # and one that is no longer in the flow isn't waited for
        self.run(stage, 'record.finish(0, "Done.")')
        assert stage.notes() == []
        self.run(stage, FAILS)
        assert stage.notes() == []

    def test_switched_off(self, stage):
        self.run(stage, REPORT)
        self.run(stage, FAILS)
        self.run(stage, FAILS, note=False)
        assert stage.notes() == []
        stage.run(REPORT, str(stage.flow), "--var", "name=x", "--no-note")
        stage.run(FAILS, str(stage.flow), "--var", "name=x", "--no-note")
        assert stage.notes() == []
        stage.run(FAILS, str(stage.flow), "--var", "name=x", "--unattended")
        assert stage.notes() == ["x - NOT UPDATED.txt"]

    def test_only_reports_have_one(self, stage):
        self.run(stage, REPORT)
        self.run(stage, FAILS)
        assert not any("rows" in name for name in stage.notes())

    def test_whoever_makes_the_report_takes_it_away(self, stage):
        report = stage.folder / "out" / "Sales 19-12.pdf"
        self.run(stage, REPORT)
        self.run(stage, FAILS)
        for _again in range(2):
            unattended.take_note_away(report)
            assert stage.notes() == []

    def test_a_day_without_customers(self, stage):
        """Nobody waits for a report that day, and the next day Bo does."""
        ran = 'step("r", "Each")\n'
        one = 'record.wrote("r", "Each", str(here / "out" / "Bo.pdf"), ' \
              'report=True, of="Bo")\n'
        done = 'record.finish(0, "Done.")\n'
        (stage.folder / "out" / "Bo.pdf").write_text("a report")
        for play in (
                one + ran, ran + f'record.lost("r", "Each", "The table '
                                 f'{runlog.NO_ROWS}")\n'):
            self.run(stage, play + done)
            assert stage.notes() == []
        self.run(stage, ran + 'record.no_report("r", "Each", "Bo")\n' + done)
        assert stage.notes() == ["Bo - NOT UPDATED.txt"]

    @pytest.mark.parametrize("each", [1, 5])
    def test_two_flows_that_save_beside_each_other(self, stage, each):
        """Weekly.md of one and Weekly.html of the other have one note, and so
        have the many reports of two regions. Each run sees to its own lines."""
        note = stage.folder / "out" / (
            "Weekly - NOT UPDATED.txt" if each == 1 else unattended._OF_MANY)
        names = {end: [f"Weekly{at or ''}.{end}" for at in range(each)]
                 for end in ("md", "html")}

        def run(end, play):
            stage.run(play.replace("NAMES", str(names[end])), str(stage.flow),
                      "--unattended", "--var", f"end={end}")

        def said():
            text = note.read_text(encoding="utf-8")
            return {end: sum(f"{name} was due" in text for name in names[end])
                    for end in names}

        works = """
            for number, name in enumerate(NAMES):
                (here / "out" / name).write_text("a report")
                record.wrote("s", "Save", str(here / "out" / name), report=True,
                             of=str(number))
            record.finish(0, "Done.")
            """
        for play in (works, FAILS, FAILS):
            for end in names:
                run(end, play)
        assert stage.notes() == [note.name]
        assert said() == {"md": each, "html": each}
        assert note.read_text(encoding="utf-8").count("was due") == 2 * each
        run("html", works)
        assert said() == {"md": each, "html": 0}
        run("md", works)
        assert stage.notes() == []

    @pytest.mark.skipif(os.path.normcase("A") == "A",
                        reason="those are two files here")
    def test_the_same_file_in_capitals(self, stage):
        self.run(stage, REPORT)
        self.run(stage, FAILS)
        put_in_place(str(stage.folder / "out" / "SALES 19-12.PDF"), b"new")
        assert stage.notes() == []

    @pytest.mark.parametrize("names", [
        ["Weekly.html", "Weekly.pdf"], ["a.pdf", "b.pdf", "c.pdf", "d.pdf"]])
    def test_a_note_about_several(self, stage, names):
        """It goes when all of them are made, and until then names the rest."""
        self.run(stage, f"""
            for number, name in enumerate({names}):
                (here / "out" / name).write_text("a report")
                record.wrote("s", "Save", str(here / "out" / name), report=True,
                             of=str(number))
            record.finish(0, "Done.")
            """)
        self.run(stage, FAILS)
        assert len(stage.notes()) == 1
        note = stage.folder / "out" / stage.notes()[0]
        while names:
            said = note.read_text(encoding="utf-8")
            assert [name for name in names if f"{name} was due" in said] == names
            assert said.count("was due on") == len(names)
            assert said.startswith("This report has" if len(names) == 1 else
                                   "These reports have")
            put_in_place(str(stage.folder / "out" / names.pop(0)), b"new")
        assert stage.notes() == []


# ----------------------------------------------------------- telling somebody

def news(outcome="worked", code=0, before=None, **said):
    def run(outcome, code, **said):
        made = runlog.Run(Path("x"), Path("y"), outcome=outcome, code=code)
        for name, value in said.items():
            if name == "not_made":
                value = [(label[0], label) for label in value]
            elif name != "sentence":
                value = [runlog.Entry(label[0], label) for label in value]
            setattr(made, name, value)
        return made
    earlier = [run("failed", 1)] + (
        [] if before is None else [run("amber", 0, **before)])
    return unattended._news("Sales", run(outcome, code, **said), earlier)


@pytest.mark.parametrize("said, told", [
    (dict(), None),
    (dict(outcome="failed", code=1, failed=["Total"]),
     ("Sales was not made", "The step Total stopped.")),
    (dict(outcome="failed", code=1, failed=["Total", "Load"], wrote=["Save"]),
     ("Sales was only made in part",
      "The steps Total, Load stopped.")),
    (dict(outcome="nothing", code=1, not_made=["Save"]),
     ("Sales was not made", "Not made: Save.")),
    (dict(outcome="failed", code=2),
     ("Sales was not made", "It could not be started.")),
    # its own words can have a value of a variable in them
    (dict(outcome="failed", code=1, sentence="The variable region was ..."),
     ("Sales was not made", "It did not do all that it should.")),
    (dict(outcome="amber", lost=["Read", "Read"]),
     ("Sales left something out",
      "The step Read could not use all that came in.")),
    (dict(outcome="amber", lost=["Read"], before=dict(lost=["Read"])), None),
    (dict(outcome="amber", lost=["Read", "Join"], before=dict(lost=["Read"])),
     ("Sales left something out",
      "The step Join could not use all that came in.")),
    (dict(outcome="amber", not_made=["Save"], before=dict(not_made=["Save"])),
     None),
    (dict(outcome="amber", not_made=["Save"], before=dict(lost=["Read"])),
     ("Sales was only made in part", "Not made: Save.")),
])
def test_what_is_worth_telling(said, told):
    assert news(**said) == told


@pytest.mark.parametrize("entry, told", [
    (dict(lost=[runlog.Entry("r", "Statements",
                             says=f"The table {runlog.NO_ROWS}.")]),
     ("Sales was not made", "The step Statements had no rows to work on.")),
    (dict(saved=[runlog.Entry("r", "Read", behind=True)]),
     ("Sales has old figures in it", "The step Read gave a saved result that "
                                     "belongs to other settings."))])
def test_what_is_told_when_it_is_new(entry, told):
    def run(**said):
        return runlog.Run(Path("x"), Path("y"), outcome="amber", code=0, **said)
    assert unattended._news("Sales", run(**entry), [run()]) == told
    assert unattended._news("Sales", run(**entry), [run(**entry)]) is None
    # a frozen step whose file has changed is one that does what it should
    frozen = runlog.Entry("r", "Read", changed=True)
    assert unattended._news("Sales", run(saved=[frozen]), [run()]) is None


def test_rows_that_fail_are_told_every_time():
    """Other rows than yesterday's, perhaps."""
    lost = runlog.Entry("r", "Statements", says=f"3 of 40 {runlog.ROWS_FAILED}."
                        " The column message says why, such as 'Fjord A/S'")
    run = runlog.Run(Path("x"), Path("y"), outcome="amber", code=0, lost=[lost])
    for earlier in ([], [run]):
        assert unattended._news("Sales", run, earlier) == (
            "Sales was only made in part",
            "Some rows failed in Statements.")


def test_the_notification_as_text(tmp_path):
    title = "Caf\u00e9 'n' \"Bar\" <1> & \u2019x\u2019 \U0001f600 was not made"
    log = tmp_path / "It's 100% caf\u00e9 & more.log"
    script = notifications.notification(title, "The step $(rm) `a stopped.", log)
    script.encode("ascii")
    (line,) = [line for line in script.splitlines() if "LoadXml" in line]
    quoted = line.partition("LoadXml('")[2].rpartition("')")[0]
    assert "'" not in quoted                # it is in quotes, and stays there
    toast = ElementTree.fromstring(quoted)
    assert [text.text for text in toast.iter("text")] == [
        title, "The step $(rm) `a stopped."]
    assert toast.get("activationType") == "protocol"
    assert toast.get("launch") == Path(os.path.realpath(log)).as_uri()
    assert "CreateToastNotifier('flograph.schedule')" in script
    assert "launch" not in notifications.notification("a", "b")


class TestWindowsIsLeftAlone:
    @pytest.fixture
    def registry(self, monkeypatch):
        """A stand-in for Python's winreg, whatever the test does."""
        kept = {}

        class Key(str):
            __enter__ = lambda self: self
            __exit__ = lambda self, *exc: None

        def there(_root, name):
            if name not in kept:
                raise FileNotFoundError(name)
            return Key(name)

        stand_in = types.SimpleNamespace(
            HKEY_CURRENT_USER="HKCU", REG_SZ=1,
            CreateKey=lambda _r, name: kept.setdefault(name, {}) and Key(name)
            or Key(name),
            SetValueEx=lambda key, name, _z, _k, value: kept[key].update(
                {name: value}),
            DeleteKey=lambda root, name: kept.pop(there(root, name)),
            OpenKey=there, CloseKey=lambda key: None)
        monkeypatch.setitem(sys.modules, "winreg", stand_in)
        monkeypatch.setattr(sys, "platform", "win32")

        def nothing(*args, **kwargs):
            raise AssertionError("a program was started")
        monkeypatch.setattr(notifications.subprocess, "run", nothing)
        return kept

    def test_switched_off(self, registry, monkeypatch):
        monkeypatch.setenv("FLOGRAPH_SCHEDULER", "off")
        assert not notifications.register_name()
        assert not notifications.forget_name()
        assert "off" in notifications.tell("a", "b") and registry == {}

    def test_one_entry_and_no_other(self, registry, monkeypatch):
        monkeypatch.setenv("FLOGRAPH_SCHEDULER", "")
        assert "isn't set up" in notifications.tell("a", "b")
        assert notifications.register_name("c:/icons/flograph.png")
        assert registry == {
            r"Software\Classes\AppUserModelId\flograph.schedule": {
                "DisplayName": "flograph", "IconUri": "c:/icons/flograph.png"}}
        assert notifications.forget_name() and registry == {}
        assert notifications.forget_name()  # it is gone, which is all it says

    def test_not_the_name_of_the_window(self):
        """What is written for that one changes the button on the taskbar."""
        app = Path(unattended.__file__).with_name("app.py").read_text("utf-8")
        assert '"flograph.flograph"' in app
        assert notifications._SENDER == "flograph.schedule"


# --------------------------------------------------------------- the real run

READS = """
NODE = {"label": "Read sales", "category": "Test", "version": "1.0",
        "inputs": [], "outputs": [("out", "any")]}
PARAMS = [{"name": "path", "type": "file_open", "default": ""}]
def run(ctx):
    with open(ctx.params["path"], encoding="utf-8") as stream:
        rows = stream.read().split()
    print("\\u2192 \\U0001f600", len(rows), "rows")
    ctx.lost("1 date, such as 31/02/2026")
    return {"out": rows}
"""

TOTAL = """
NODE = {"label": "Total", "category": "Test", "version": "1.0", "inputs": [("value", "any")], "outputs": [("out", "any")]}
def run(ctx, value):
    %s
    return {"out": len(value)}
"""


class Flow:
    """A project with a step that reads a file, one that has code of its own
    and one that saves a report with that in it."""

    def __init__(self, stage, registry, total="pass"):
        self.stage, self.registry, self.graph = stage, registry, Graph()
        self.data = stage.folder / "caf\u00e9 sales.csv"
        self.data.write_text("1 2 3", encoding="utf-8")
        self.read = self.step(READS, "Read sales", path=str(self.data))
        self.total = self.step(TOTAL % total, "Total")
        self.graph.connect(self.read.id, "out", self.total.id, "value")
        self.save()

    def step(self, code, label, **params):
        kind = "flograph.scripting.python_script"
        node = self.graph.add_node(self.registry.instantiate(
            code if code.startswith("flograph.") else kind))
        if not code.startswith("flograph."):
            self.graph.set_code(node.id, code)
        self.graph.set_label(node.id, label)
        for name, value in params.items():
            self.graph.set_param(node.id, name, value)
        return node

    def report(self):
        page = self.graph.add_page(Page(id="p", title="Sales", kind="report",
                                        body="# Sales\n\nAll well."))
        return self.step("flograph.io.save_report_markdown", "Save report",
                         page=page.id, path=str(self.stage.folder / "Sales.md"))

    def save(self):
        self.graph.set_date_order("day")
        serialization.save(self.graph, self.stage.flow)

    def run(self, *args, **rest):
        """With nothing in place of the run."""
        script = OUTSIDE.replace("unattended.run_command =", "_ =")
        return self.stage.run("", *args, outside=script, **rest)


@pytest.fixture(scope="module")
def registry():
    made = NodeRegistry()
    made.load_builtins()
    return made


class TestTheRealRun:
    def test_one_that_works(self, stage, registry):
        flow = Flow(stage, registry)
        save = flow.report()
        off = flow.step(TOTAL % "pass", "Handed on")
        flow.graph.connect(flow.total.id, "out", off.id, "value")
        flow.graph.set_bypassed(off.id, True)
        flow.save()
        run = flow.run()
        assert stage.code == 0 and run.outcome == "amber", stage.log()
        steps = {step.label: step for step in run.steps}
        assert set(steps) == {"Read sales", "Total", "Save report"}
        assert {step.outcome for step in run.steps} == {"ran"}
        assert [(e.label, e.path) for e in run.read] == [
            ("Read sales", str(flow.data))]
        assert abs(run.read[0].when.timestamp()
                   - flow.data.stat().st_mtime) < 2
        assert [e.says for e in run.lost] == ["1 date, such as 31/02/2026"]
        report = stage.folder / "Sales.md"
        assert [(e.node_id, e.path, e.report) for e in run.wrote] == [
            (save.id, str(report), True)]
        assert "[Read sales] \u2192 \U0001f600 3 rows" in stage.log()
        assert run.news[0] == "Weekly sales left something out"

        assert flow.run().news == ("", "")
        assert "No file it is known to read has changed" in \
            stage.log().splitlines()[-1]

        # and it is switched off, a note is put, and whoever saves the report
        # some other way takes it away again
        old = datetime(2026, 12, 19).timestamp()
        os.utime(report, (old, old))
        flow.graph.set_active(save.id, False)
        flow.save()
        run = flow.run()
        assert stage.notes() == ["Sales - NOT UPDATED.txt"]
        assert [node_id for node_id, _label in run.not_made] == [save.id]
        put_in_place(str(report), b"again")
        assert stage.notes() == []

    def test_one_that_fails(self, stage, registry):
        flow = Flow(stage, registry, "print('about to fail'); 1 / 0")
        flow.run()
        run = stage.last()
        assert stage.code == 1 and run.outcome == "failed"
        assert [step.label for step in run.failed] == ["Total"]
        assert "[Total]" in run.failed[0].trace
        assert "line 4" in run.failed[0].trace
        assert run.news == ("Weekly sales was not made",
                            "The step Total stopped. Click to see why.")
        log = stage.log()
        assert "[Total] about to fail" in log and "line 4" in log

    def test_one_whose_step_ends_the_process(self, stage, registry):
        flow = Flow(stage, registry, "import os; os._exit(3)")
        run = flow.run()
        assert stage.code == 1
        assert run.sentence == "flograph stopped in the middle, at [Total]."

    @pytest.mark.parametrize("hangs", [
        "import time; time.sleep(600)",
        # this one holds Python's lock, so nothing inside can end it
        "import re; re.match('(a+)+$', 'a' * 64 + 'b')"])
    def test_one_that_hangs(self, stage, registry, hangs):
        flow = Flow(stage, registry, hangs)
        run = flow.run(str(stage.flow), "--timeout", "2m", change=UNTIL_TOTAL)
        assert stage.code == 1 and run.code == 1
        assert run.sentence == ("It took longer than its time limit of 2 "
                                "minutes, at [Total], and was ended.")
        assert not any(psutil.pid_exists(pid) and
                       psutil.Process(pid).create_time() * 1000 - began < 1000
                       for pid, began in run.processes)

    def test_no_key_is_left_anywhere(self, stage, registry):
        """Typed into a step, in the .env file, printed, raised, cut short, and
        given on the command line."""
        password = "correct-horse-battery-staple"
        stage.user.mkdir()
        (stage.user / ".env").write_text(f"SHOP_PASSWORD={password}\n")
        flow = Flow(stage, registry, (
            f"print('{KEY}'); print('x' * 1995 + '{password}'); "
            f"print('Bearer {KEY}'); raise RuntimeError('401 {KEY} {password}')"))
        flow.report()
        flow.step("flograph.util.variables", "Settings",
                  assignments="api_key = none")
        flow.save()
        given = "gone-with-the-wind-1939"
        flow.run(str(stage.flow), "--var", f"api_key={given}", "--unattended")
        assert stage.code == 1 and [s.label for s in stage.last().failed]
        kept = b"".join(path.read_bytes() for path in
                        (stage.user / "runs").rglob("*") if path.is_file())
        said = (stage.out + stage.err).encode()
        assert b"RuntimeError" in kept
        for needle in secrets.needles([KEY, password, given]):
            assert needle not in kept and needle not in said

    def test_a_flow_that_runs_another(self, stage, registry):
        """The other one is part of this run and has no record of its own."""
        child = Stage(stage.folder / "caf\u00e9")
        inner = Flow(child, registry, "print('\\u017c\\u00f3\\u0142w')")
        out = inner.step("flograph.scripting.flow_output", "Out", name="total")
        inner.graph.connect(inner.total.id, "out", out.id, "value")
        inner.save()
        flow = Flow(stage, registry)
        flow.step("flograph.scripting.run_flow", "Run the other",
                  project=str(child.flow), output="total")
        flow.save()
        run = flow.run()
        assert stage.code == 0, stage.log()
        assert "\u017c\u00f3\u0142w" in stage.log()
        assert "Run the other" in [step.label for step in run.steps]
        assert len(list((stage.user / "runs").iterdir())) == 1

    def test_a_plain_run_leaves_nothing(self, stage, registry):
        Flow(stage, registry)
        done = subprocess.run([sys.executable, "-m", "flograph", "run",
                               str(stage.flow)], env=stage.env,
                              capture_output=True)
        assert done.returncode == 0
        assert not (stage.user / "runs").exists() and stage.last() is None

    def test_no_folder_to_write_it_in(self, stage, registry):
        """Then what is known is on the screen, and all else is as it is."""
        flow = Flow(stage, registry)
        save, report = flow.report(), stage.folder / "Sales.md"
        flow.graph.connect(flow.total.id, "flow", save.id, "flow")
        path = stage.schedule(reports={save.id: str(report)})
        (stage.user / "runs").write_text("a file where the folder should be")
        told = "unattended.tell = lambda *said: print('TOLD', *said)"

        def run(total):
            flow.graph.set_code(flow.total.id, TOTAL % total)
            flow.save()
            flow.run("--schedule", path, change=told)

        run("ctx.lost('x')")
        assert stage.code == 0 and "can't be written" in stage.err
        assert "It worked: 3 steps ran" in stage.out and report.exists()
        old = datetime(2026, 12, 19).timestamp()
        os.utime(report, (old, old))
        run("print('about to fail'); 1 / 0")
        assert stage.code == 1 and "[Total] FAILED: " in stage.err
        assert "about to fail" in stage.err and '{"do"' not in stage.err
        assert stage.notes() == ["Sales - NOT UPDATED.txt"]
        assert ("TOLD Weekly sales was not made The step Total stopped. There "
                "is no log of it: flograph's own folder can't be written to. "
                "None") in stage.out
        run("pass")
        assert stage.code == 0 and stage.notes() == []

    def test_a_disk_that_is_full_for_a_moment(self, stage, registry):
        """The report has been made, on another disk."""
        flow = Flow(stage, registry, """
    from flograph.engine import runlog
    def full(self, file, line):
        self._give_up(OSError(28, "No space left on device"))
        return False
    runlog.Writer._write = full""")
        save = flow.report()
        flow.graph.connect(flow.total.id, "flow", save.id, "flow")
        flow.save()
        run = flow.run()
        assert stage.code == 0 and run.outcome == "amber", stage.log()
        assert [e.path for e in run.wrote] == [str(stage.folder / "Sales.md")]
        assert not run.at_work() and len(run.steps) == 3
        assert "Part of this log is missing" in stage.log()
        assert stage.log().splitlines()[-1].endswith(run.sentence)

    @pytest.mark.skipif(sys.platform != "win32",
                        reason="only Windows has a Python with no output")
    def test_as_a_task_starts_it(self, stage, registry):
        """By pythonw.exe, in a folder of Windows' own."""
        Flow(stage, registry, "print('hello')")
        python = Path(sys.executable).with_name("pythonw.exe")
        done = subprocess.run(
            [str(python), "-c", "import sys; assert sys.stdout is None; "
             "from flograph.cli import main; sys.exit(main())",
             "run", "--schedule", stage.schedule()],
            env=stage.env, cwd=os.environ["SystemRoot"])
        run = stage.last()
        assert done.returncode == 0 and run.by == "schedule"
        assert run.outcome == "amber" and "[Total] hello" in stage.log()


# ----------------------------------------------------------- the command line

class TestTheCommandLine:
    @pytest.mark.parametrize("args, there", [
        (["a.flograph"], False), (["a.flograph", "--var", "x=1"], False),
        (["a.flograph", "--record", "x.jsonl"], False),
        (["a.flograph", "--unattended"], True),
        (["a.flograph", "--timeout", "2h"], True),
        (["a.flograph", "--timeout=2h"], True), (["--schedule", "x"], True),
        (["a.flograph", "--unattended", "--help"], False)])
    def test_who_gets_it(self, monkeypatch, args, there):
        went = []
        monkeypatch.setattr(unattended, "main",
                            lambda argv: went.append(True) or 0)
        monkeypatch.setattr("flograph.engine.headless.main",
                            lambda argv: went.append(False) or 0)
        assert cli.main(["run", *args]) == 0 and went == [there]

    def test_what_is_understood(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        job = unattended._job(["a=b.flograph", "--var=x=1=2", "--var", "y=",
                               "--timeout=1h30m", "--no-note"])
        assert job.flow == str(tmp_path / "a=b.flograph")
        assert job.values == {"x": "1=2", "y": ""}
        assert (job.limit, job.note) == (5400, False)

    @pytest.mark.parametrize("args, says", [
        (["--unattended"], "no project"), (["a", "b", "--unattended"], "one"),
        (["a", "--timeout"], "needs a value"), (["a", "--timeout", "90"], "2h"),
        (["a", "--timeout", "0m"], "2h"), (["a", "--var", "9=1"], "name=value"),
        (["a", "--unattended", "--capture-output", "x"], "--capture-output"),
        (["--schedule", "x.json", "--var", "a=1"], "nothing else")])
    def test_what_makes_no_sense(self, args, says, capsys):
        assert unattended.main(args) == 2
        assert says in capsys.readouterr().err

    def test_with_nobody_to_say_it_to(self, monkeypatch):
        """pythonw.exe has no output at all, and Windows starts that one."""
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        assert unattended.main(["--unattended"]) == 2
