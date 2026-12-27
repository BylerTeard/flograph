"""The record of a run with nobody there (`engine.runlog`): what is written,
what is read back whatever state the file is in, that no key gets in, and that
it stays small. No Qt, and no run: those are in test_unattended.py."""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

import pytest

from flograph import secrets
from flograph.engine import runlog
from flograph.engine.runlog import Writer

FLOW = "Weekly sales.flograph"
KEY = "sk-demo-7fQ2xLr9TzK4mWv8Yb3N"
MADE = datetime(2026, 12, 19, 7, 0)


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOGRAPH_USER_DIR", str(tmp_path / "user"))
    return tmp_path


def name(number, at):
    return f"{number + 1:05}-{at:%Y%m%d-%H%M%S}-7.jsonl"


def record(flow, number=0, code=0, schedule="", values=None, over=True,
           lost=False, **finish):
    """A whole run. The higher its number, the later it was."""
    at = MADE + timedelta(days=number)
    writer = Writer(runlog.folder(flow) / name(number, at))
    writer.start(flow, "0.1.32", "schedule", schedule, values or {}, 240, at)
    writer.begins("a1", "Total")
    if lost:
        writer.lost("a1", "Total", "1 row")
    writer.ends("a1", "Total", "ran", 1.5)
    if over:
        writer.finish(code, "4 of 4 steps done.", **finish)
    writer.close()
    return writer


def test_what_is_written_comes_back(folder):
    flow, sales = folder / FLOW, str(folder / "sales.csv")
    writer = Writer(runlog.new_path(flow))
    writer.start(flow, "0.1.33", "schedule", "3f2a91bc", {"region": "South"},
                 240, datetime(2026, 12, 26, 7))
    writer.begins("a1", "Read sales")
    writer.read("a1", "Read sales", sales, datetime(2026, 12, 26, 6, 41),
                [120, 5])
    writer.ends("a1", "Read sales", "ran", 0.25)
    writer.lost("a1", "Read sales", "3 dates, such as 31/02/2026")
    writer.left_out("b2", "Ask me", "it runs only when asked")
    writer.used_saved("c3", "Prices", datetime(2026, 12, 12, 9), True)
    writer.used_saved("c4", "Rates", behind=True)
    writer.begins("d4", "Save weekly sales")
    writer.wrote("d4", "Save weekly sales", str(folder / "a.pdf"), report=True)
    writer.ends("d4", "Save weekly sales", "ran", 2)
    writer.finish(0, "4 of 5 steps done.", 0, [("b2", "Ask me")])
    writer.close()

    run = runlog.last(flow)
    assert (run.flow, run.version, run.by) == (str(flow), "0.1.33", "schedule")
    assert run.schedule == "3f2a91bc" and run.values == {"region": "South"}
    assert run.due == datetime(2026, 12, 26, 7) and run.limit_minutes == 240
    assert run.started <= run.ended <= datetime.now() + timedelta(seconds=1)
    assert [(s.label, s.outcome, s.seconds) for s in run.steps] == [
        ("Read sales", "ran", 0.25), ("Save weekly sales", "ran", 2)]
    assert [(e.path, e.when, e.sig) for e in run.read] == [
        (sales, datetime(2026, 12, 26, 6, 41), "[120, 5]")]
    assert [e.says for e in run.lost] == ["3 dates, such as 31/02/2026"]
    assert [e.says for e in run.left_out] == ["it runs only when asked"]
    assert [(e.when, e.changed, e.behind) for e in run.saved] == [
        (datetime(2026, 12, 12, 9), True, False), (None, False, True)]
    assert [(e.path, e.report) for e in run.wrote] == [
        (str(folder / "a.pdf"), True)]
    assert run.not_made == [("b2", "Ask me")]
    assert (run.code, run.outcome) == (0, "amber")


def test_the_log_begins_and_ends_with_what_matters(folder):
    writer = record(folder / FLOW)
    lines = writer.log.read_text(encoding="utf-8").splitlines()
    assert "Weekly sales, run by flograph 0.1.32" in lines[0]
    assert str(folder / FLOW) in lines[1]
    assert "Planned for 19 December 2026 at 07:00, started on" in lines[2]
    assert lines[-1].endswith("4 of 4 steps done.")


@pytest.mark.parametrize("code, said, outcome", [
    (0, {}, "worked"),
    (0, {"not_made": [("b", "Save")]}, "amber"),
    (1, {"not_made": [("b", "Save")]}, "nothing"),
    (1, {"not_made": [("b", "Save")], "not_reached": 2}, "failed"),
    (1, {}, "failed"),
    (2, {}, "failed"),
])
def test_how_it_went(folder, code, said, outcome):
    record(folder / FLOW, code=code, **said)
    assert runlog.last(folder / FLOW).outcome == outcome


def test_one_that_left_something_out_is_amber(folder):
    record(folder / FLOW, lost=True)
    assert runlog.last(folder / FLOW).outcome == "amber"


@pytest.mark.parametrize("changed, behind, outcome", [
    (True, False, "worked"),    # that is what freezing is for
    (False, True, "amber")])
def test_one_with_a_saved_result(folder, changed, behind, outcome):
    """It was worked out for another region, say, than this run is for."""
    writer = Writer(runlog.new_path(folder / FLOW))
    writer.start(folder / FLOW, "1", "command")
    writer.used_saved("a", "Read", None, changed, behind)
    writer.finish(0, "Done.")
    writer.close()
    assert runlog.last(folder / FLOW).outcome == outcome
    assert ("although its settings, or something above it, have changed since"
            in writer.log.read_text(encoding="utf-8")) == behind


def test_running_and_stopped(folder):
    """Without a last line it is the process that says which of the two."""
    writer = Writer(runlog.new_path(folder / FLOW))
    writer.start(folder / FLOW, "1", "command")
    writer.begins("a1", "Read sales")
    writer.ends("a1", "Read sales", "ran", 1)
    writer.begins("b2", "Load orders")
    writer.close()
    run = runlog.last(folder / FLOW)
    assert run.outcome == "running" and run.sentence == ""

    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    said = writer.path.read_text(encoding="utf-8").splitlines()
    first = {**json.loads(said[0]), "pid": gone.pid, "began": 1}
    writer.path.write_text("\n".join([json.dumps(first), *said[1:]]),
                           encoding="utf-8")
    run = runlog.last(folder / FLOW)
    assert run.outcome == "stopped"
    assert run.sentence == "flograph stopped in the middle, at [Load orders]."


def test_two_writers_add_to_one_record(folder):
    """The process that watches starts it, and the run goes on with it."""
    outside = Writer(runlog.new_path(folder / FLOW))
    outside.start(folder / FLOW, "1", "command")
    inside = Writer(outside.path)
    inside.begins("a1", "Total")
    inside.close()
    outside.finish(1, "It was ended.")
    outside.close()
    run = runlog.last(folder / FLOW)
    assert run.flow and [s.label for s in run.steps] == ["Total"]
    assert run.sentence == "It was ended." and len(run.processes) == 2


def test_what_could_not_be_written_is_known_all_the_same(folder, monkeypatch):
    """The disk was full for a moment, in the middle of a line."""
    flow, handed = folder / FLOW, []
    outside = Writer(runlog.new_path(flow))
    outside.start(flow, "1", "command")
    inside = Writer(outside.path, handed.append)
    inside.begins("a1", "Total")

    class Full:
        def __init__(self, file):
            self.write_some, self.close = file.write, file.close

        def write(self, data):
            self.write_some(data[:9])
            raise OSError(28, "No space left on device")

    inside._files = {path: Full(file) for path, file in inside._files.items()}
    inside.ends("a1", "Total", "ran", 1)
    inside.wrote("a1", "Total", "a.pdf", report=True)
    inside.finish(0, "Done.")
    assert len(handed) == 3 and not inside.works
    assert outside.run().code is None and not runlog.is_over(outside.path)
    outside.take_in(handed)
    outside.close()
    run = runlog.last(flow)
    assert (run.code, run.sentence) == (0, "Done.")
    assert [e.path for e in run.wrote] == ["a.pdf"] and not run.at_work()
    assert runlog.is_over(outside.path)
    assert "Part of this log is missing" in outside.log.read_text("utf-8")


@pytest.mark.parametrize("damage", [
    lambda data: b"",
    lambda data: data[: len(data) // 2],
    lambda data: data[len(data) // 2:],
    lambda data: b"\x00\xff\x80" * 500,
    lambda data: data.replace(b'"id"', b'"ix"'),
    lambda data: b'[1, 2]\n"x"\n7\nnull\n{}\n{"do": "finish"}\n'
                 b'{"do": "start"}\n{"do": "ends", "id": null, "seconds": "x"}\n'
                 b'{"do": "process", "pid": 99999999999999999999, "began": 1}\n'
                 b'{"do": "read", "id": "a", "when": "yesterday"}\n'
                 b'{"do": "start", "flow": "x", "limit": 1' + b"0" * 400
                 + b'}\n{"do": "finish", "code": Infinity}\n' + data,
])
def test_a_damaged_record_is_read_as_far_as_it_goes(folder, damage):
    writer = record(folder / FLOW)
    writer.path.write_bytes(damage(writer.path.read_bytes()))
    run = runlog.last(folder / FLOW)
    assert run.started == MADE or run.started.date() == datetime.now().date()
    assert run.outcome in ("worked", "running", "stopped")
    assert runlog.read(folder / "not there.jsonl").outcome == "stopped"


def test_the_same_flow_has_one_folder(folder, monkeypatch):
    monkeypatch.chdir(folder)
    assert runlog.folder(FLOW) == runlog.folder(folder / "x" / ".." / FLOW)
    assert runlog.folder(FLOW).name.startswith("Weekly sales-")
    other = folder / "elsewhere" / FLOW
    assert runlog.folder(other) != runlog.folder(FLOW)
    assert runlog.runs(other) == [] and runlog.last(other) is None


def test_the_last_run_of_one_schedule(folder):
    flow = folder / FLOW
    record(flow, 0, schedule="aaaaaaaa")
    record(flow, 1, schedule="bbbbbbbb")
    assert runlog.last(flow).schedule == "bbbbbbbb"
    assert runlog.last(flow, "aaaaaaaa").due == MADE
    assert runlog.last(flow, "cccccccc") is None
    assert [run.schedule[0] for run in runlog.runs(flow)] == ["b", "a"]


def test_the_last_one_is_the_one_made_last(folder, monkeypatch):
    """Whatever the clock said: somebody flew west with the PC, or the clocks
    went back, or were put right."""
    flow, said = folder / FLOW, ["220003", "220001", "220001", "210000"]
    for number, at in enumerate(said):
        monkeypatch.setattr(runlog.time, "strftime",
                            lambda form, *_at, at=at: f"20261226-{at}")
        writer = Writer(runlog.new_path(flow))
        monkeypatch.undo()
        monkeypatch.setenv("FLOGRAPH_USER_DIR", str(folder / "user"))
        writer.start(flow, str(number), "schedule", "3f2a91bc")
        writer.close()
        # one that is written in later is not later for it
        os.utime(writer.path, (1e9 - number, 1e9 - number))
        assert at in writer.path.name       # as the clock on the wall had it
        assert runlog.last(flow, "3f2a91bc").version == str(number)
    assert [run.version for run in runlog.runs(flow)] == ["3", "2", "1", "0"]
    monkeypatch.setattr(runlog, "RUNS_KEPT", 2)
    runlog.tidy(flow)
    assert [run.version for run in runlog.runs(flow)][:2] == ["3", "2"]


class TestNoKeyGetsIn:
    def everything(self, folder):
        return b"".join(path.read_bytes() for path in
                        (folder / "user").rglob("*") if path.is_file())

    def test_wherever_it_stands(self, folder):
        password = "correct horse;battery"      # looks like nothing
        writer = Writer(runlog.new_path(folder / FLOW))
        writer.hide([password])
        writer.start(folder / FLOW, "1", "command",
                     values={"api_key": KEY, "say": f"Bearer {KEY}"})
        for word in (KEY, password):
            text = f"calling with {word} now"
            writer.begins("a", text)
            writer.says("Ask", text)
            writer.says("Ask", "x" * 1990 + word)       # cut short in it
            writer.failed("a", "Ask", text, f"line one\n  {text}\n")
            writer.lost("a", "Ask", text)
            writer.left_out("a", "Ask", text)
            writer.read("a", "Ask", f"https://x.test/?token={word}")
            writer.wrote("a", "Ask", f"c:/{word}/a.csv")
            writer.remark(text)
            writer.news(text, text)
        writer.finish(1, f"failed with {KEY} and {password}", 0,
                      [("a", f"the {password}")])
        writer.close()
        there = self.everything(folder)
        assert b"calling with <hidden" in there
        for needle in secrets.needles([KEY, password]):
            assert needle not in there

    def test_a_text_in_a_line_of_code(self, folder):
        """Nothing tells that it is a password: it has no name."""
        writer = Writer(runlog.new_path(folder / FLOW))
        writer.failed("a", "Load", "no connection", "\n".join([
            "Traceback (most recent call last):",
            '  File "<node:a>", line 12, in run',
            "    db = connect('db.test', user, 'FAKE-Horse-41z')",
            '  File "C:/lib/db.py", line 3, in connect',
            '    raise OSError("no connection")', "OSError: no connection"]))
        writer.close()
        there = self.everything(folder).decode()
        assert "FAKE" not in there and "db.test" not in there
        assert "    db = connect('\u2026', user, '\u2026')\n" in there
        assert '    raise OSError("\u2026")\n' in there
        assert 'File "[Load]", line 12, in run' in there

    def test_a_text_in_a_module_of_ones_own(self, folder):
        """It lies beside the flow, and may have a text over several lines.
        A step can print such a traceback as well, line by line."""
        shops = folder / "shops.py"
        shops.write_text("def orders(row):\n    return f'''select\n      "
                         "identified by FAKE-Horse-41z {row['x']}'''\n",
                         encoding="utf-8")
        step = "import shops\nsql = '''login\n  sa FAKE-Kettle-73q'''\n"
        trace = "\n".join([
            "Traceback (most recent call last):",
            '  File "<node:a>", line 3, in run', "    sa FAKE-Kettle-73q'''",
            '  File "C:/lib/no_code.py", line 1, in found',
            f'  File "{shops}", line 3, in orders',
            "    identified by FAKE-Horse-41z {row['x']}'''",
            f'  File "{shops}", line 2, in orders',
            "    return connect('FAKE-1',", "                   'FAKE-2')",
            "                   ~~~~~~~^^", "KeyError: 'x'"])
        for how in ("fails", "prints", "dies"):
            writer = Writer(runlog.new_path(folder / FLOW))
            if how == "fails":
                writer.failed("a", "Load", "no 'x'", trace, step)
            elif how == "dies":
                writer.remark(trace)
            else:
                for line in trace.splitlines():
                    writer.says("Load", line)
                    writer.says("Other", "a 'text' of another step")
            writer.close()
            said = writer.log.read_text(encoding="utf-8")
            assert "FAKE-Horse" not in said and "FAKE-1" not in said
            assert "FAKE-2" not in said and "~~~~^^" in said
            assert "KeyError: 'x'" in said and "no_code.py" in said
            assert how != "fails" or "Kettle" not in said
            assert how != "prints" or "a 'text' of another step" in said

    def test_a_call_over_several_lines(self, folder):
        """From Python 3.13 on a traceback shows them all. In the later ones a
        text can go on that began in one above."""
        (folder / "ftp.py").write_text(
            "def fetch(send):\n    send(\'\'\'open ftp.example\n"
            "    user sales FAKE-Horse-41z\n    get today.csv\'\'\')\n")
        writer = Writer(runlog.new_path(folder / FLOW))
        writer.failed("a", "Load", "no connection", "\n".join([
            "Traceback (most recent call last):",
            f'  File "{folder / "ftp.py"}", line 2, in fetch',
            "    send(\'\'\'open ftp.example", "    ~~~~^^^^^^^^^^^^^^^^^^^",
            "    ", "    \tuser sales FAKE-Horse-41z",
            "    \u00a0\u3000pass FAKE-Kettle-73q",
            "    \t^^^^^^^^^^^^^^^^^^^^^^^^^",
            "    get today.csv\'\'\')", "    ^^^^^^^^^^^^^^^^^",
            '  File "C:/lib/net.py", line 3, in send',
            "    raise OSError(why, 41)", "OSError: no connection",
            "    and more of what it says"]))
        writer.close()
        said = writer.log.read_text(encoding="utf-8")
        assert "FAKE" not in said and "ftp.example" not in said
        assert "~~~~^^^^" in said and "raise OSError(why, 41)" in said
        assert "and more of what it says" in said

    def test_a_list_that_only_begins_like_a_line_of_code(self, folder):
        """A step says what is wrong in a file of data."""
        writer = Writer(runlog.new_path(folder / FLOW))
        said = ['File "orders.csv", line 12:', "    no amount", "    no date",
                "    no customer"]
        for line in said:
            writer.says("Check", line)
        writer.close()
        there = writer.log.read_text(encoding="utf-8")
        assert all(line.strip() in there for line in said)

    def test_what_a_password_box_takes(self, folder):
        """An ordinary word, too: it stands beside the name of the variable."""
        writer = Writer(runlog.new_path(folder / FLOW))
        writer.start(folder / FLOW, "1", "command", boxed={"login"},
                     values={"login": "invoices", "region": "North"})
        writer.close()
        there = self.everything(folder)
        assert b"invoices" not in there and b"With region = North" in there
        assert b"With login = <hidden" in there
        assert set(runlog.read(writer.path).values) == {"login", "region"}

    def test_ordinary_text_is_left_alone(self, folder):
        writer = Writer(runlog.new_path(folder / FLOW))
        writer.says("Total", "1,204 rows, customer_key as text, 4096 tokens")
        writer.close()
        assert b"1,204 rows, customer_key as text, 4096 tokens" in \
            self.everything(folder)


class TestItStaysSmall:
    def test_a_step_that_prints_and_prints(self, folder, monkeypatch):
        monkeypatch.setattr(runlog, "LOG_BYTES", 5_000)
        writer = Writer(runlog.new_path(folder / FLOW))
        for row in range(3_000):
            writer.says("Talks", f"row {row} of many")
        writer.begins("b", "Next")          # flograph's own words go in
        writer.failed("a", "Talks", "gave up", "File <node:a>, line 3")
        writer.finish(1, "Talks failed.")
        writer.close()
        text = writer.log.read_text(encoding="utf-8")
        assert "row 5 of many" in text and "row 1000 of many" not in text
        assert "[Next] starts" in text
        kept = text.count("of many")
        assert text.count("row 2999 of many") == 1 and "row 2801 of" in text
        assert f"{3_000 - kept:,} lines that steps printed are left out" in text
        assert text.index("row 2999") < text.index("[Talks] FAILED: gave up")
        assert "    File [Talks], line 3" in text

    def test_so_many_runs_and_the_last_good_one(self, folder):
        flow = folder / FLOW
        record(flow, 0)
        record(flow, 1, not_made=[("b", "Save")])
        record(flow, 2)
        record(flow, 3, not_made=[("b", "Save")])
        record(flow, 4, schedule="aaaaaaaa")
        for day in range(5, 40):
            record(flow, day, code=1)
        runlog.tidy(flow)
        days = [(run.due - MADE).days for run in reversed(runlog.runs(flow))]
        assert days == [2, 3, 4, *range(10, 40)]
        assert len(list(runlog.folder(flow).glob("*.log"))) == len(days)

    def test_the_oldest_logs_go_when_it_is_too_much(self, folder, monkeypatch):
        a, b = folder / "a.flograph", folder / "b.flograph"
        writers = [record(flow, day) for day in range(3) for flow in (a, b)]
        for age, writer in enumerate(reversed(writers)):
            when = time.time() - age * 3600
            for path in (writer.path, writer.log):
                os.utime(path, (when, when))
        total = sum(p.stat().st_size for w in writers for p in (w.path, w.log))
        first = writers[0].log.stat().st_size
        monkeypatch.setattr(runlog, "ALL_BYTES", total - first - 1)
        runlog.tidy(b)
        assert [w.log.exists() for w in writers] == [False] * 2 + [True] * 4
        assert all(w.path.exists() for w in writers)

    def test_a_flow_that_is_run_for_another_day_each_time(self, folder):
        """The last good run is kept for as many sets of values as there are
        runs, and not for each that there ever was."""
        for day in range(70):
            record(folder / FLOW, day, values={"day": str(day)},
                   code=day % 2)
        runlog.tidy(folder / FLOW)
        kept = [(run.due - MADE).days for run in runlog.runs(folder / FLOW)]
        assert kept == [*range(69, 39, -1), *range(38, 8, -2)]

    def test_the_log_of_the_newest_run_stays(self, folder, monkeypatch):
        writers = [record(folder / FLOW, day) for day in range(3)]
        monkeypatch.setattr(runlog, "ALL_BYTES", 0)
        runlog.tidy(folder / FLOW)
        assert [w.log.exists() for w in writers] == [False, False, True]

    def test_what_a_run_printed_is_not_left_there(self, folder):
        """The PC was switched off in the middle of one."""
        record(folder / FLOW)
        printed = runlog.folder(folder / FLOW) / "tmp4x7.out"
        printed.write_text(KEY)
        runlog.tidy(folder / FLOW)
        assert not printed.exists() and runlog.last(folder / FLOW)

    def test_nothing_else_in_the_folder_is_touched(self, folder, monkeypatch):
        flow = folder / FLOW
        record(flow, 0)
        mine = runlog.folder(flow) / "my notes.log"
        mine.write_text("x" * 1_000)
        monkeypatch.setattr(runlog, "RUNS_KEPT", 0)
        monkeypatch.setattr(runlog, "ALL_BYTES", 0)
        runlog.tidy(flow)
        assert mine.exists()


def test_a_folder_that_cant_be_written_costs_a_line(folder, capsys):
    (folder / "user").write_text("a file where the folder should be")
    writer = Writer(runlog.new_path(folder / FLOW))
    writer.start(folder / FLOW, "1", "command")
    writer.says("Total", "hello")
    writer.finish(0, "Done.")
    assert not writer.works
    said = capsys.readouterr().err
    assert said.count("\n") == 1 and "can't be written" in said


def test_letters_no_file_can_hold(folder):
    writer = Writer(runlog.new_path(folder / FLOW))
    writer.says("Caf\u00e9", "\u2192 \u0416 \U0001f600 \ud800")
    writer.failed("a", "\ud800", "\ud800")
    writer.close()
    text = writer.log.read_text(encoding="utf-8")
    assert "[Caf\u00e9] \u2192 \u0416 \U0001f600 ?" in text
    assert runlog.last(folder / FLOW).failed[0].label == "?"


class TestNothingItReadsHasChanged:
    def run(self, folder, number, sig, **rest):
        at = MADE + timedelta(days=number)
        flow = folder / FLOW
        writer = Writer(runlog.folder(flow) / name(number, at))
        writer.start(flow, "1", "schedule", **rest)
        writer.read("a", "Read sales", "sales.csv", at, sig)
        writer.finish(0, "Done.")
        writer.close()
        return writer.log.read_text(encoding="utf-8").splitlines()[-1]

    def test_said_when_it_is_so(self, folder):
        same = "Done. No file it is known to read has changed since the last run."
        assert self.run(folder, 0, [1, 2]).endswith("Done.")
        assert self.run(folder, 1, [1, 2]).endswith(same)
        assert self.run(folder, 2, [1, 3]).endswith("Done.")

    def test_not_said_when_nobody_can_know(self, folder):
        self.run(folder, 0, None)
        assert self.run(folder, 1, None).endswith("Done.")

    def test_not_said_of_a_run_for_something_else(self, folder):
        self.run(folder, 0, [1, 2], values={"region": "North"})
        assert self.run(folder, 1, [1, 2], values={"region": "South"}
                        ).endswith("Done.")


@pytest.mark.parametrize("seconds, words", [
    (1, "1 second"), (45, "45 seconds"), (120, "2 minutes"),
    (3600, "1 hour"), (5400, "1 hour 30 minutes"), (14400, "4 hours")])
def test_how_long_in_words(seconds, words):
    assert runlog.span_in_words(seconds) == words


CHECK = """
import sys
import flograph.unattended, flograph.engine.runlog
heavy = [name for name in sys.modules if name.split(".")[0] in
         ("PySide6", "shiboken6", "pandas", "numpy", "matplotlib")]
assert not heavy, heavy
from flograph.engine import ExecutionEngine     # and this one still works
assert "PySide6" in sys.modules
"""


def test_the_process_that_watches_needs_no_qt_and_no_pandas():
    done = subprocess.run([sys.executable, "-c", CHECK], capture_output=True,
                          text=True)
    assert done.returncode == 0, done.stderr
