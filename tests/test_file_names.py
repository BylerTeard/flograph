"""File names with values in them: `out/${customer}.pdf`.

A value may hold what no file name can. Written as it is, *Fjord A/S* became a
file S.pdf in a folder "Fjord A", and *Beta: West* an empty file Beta with the
report in a part of it that Windows shows nobody, without an error.

What a name can hold depends on the system. So the rule is told here which one
it is for, and each test is the same wherever it runs.
"""
import os
import sys
import unicodedata
from datetime import datetime

import pytest

from flograph.core import Graph, file_names
from flograph.core.varlinks import (
    VariableError, fill_path, substitute_params,
)
from flograph.engine import ExecutionEngine
from flograph.engine.report_export import (
    ReportExportError, safe_name, target_path,
)

VARIABLES = "flograph.util.variables"


WINDOWS, WINDOWS_10, LINUX, MAC = "win32", "win10", "linux", "darwin"


def filled(setting, value, from_row=(), system=WINDOWS, saves=True):
    return fill_path(setting, {"c": value, "none": ""}, {"DIR": "D:/a"},
                     from_row, saves, system=system)


class TestAValueInTheName:

    @pytest.mark.parametrize("value, name", [
        ("Beta: West", "Beta- West"),
        ("2026-12-26 07:30", "2026-12-26 07-30"),
        ('a*b?c"d<e>f|g', "a-b-c-d-e-f-g"),
        ("two\nlines\tand a tab", "two-lines-and a tab"),
        ("St. Mary", "St. Mary"),
        ("Ærø & Sønner (2026)", "Ærø & Sønner (2026)"),
        (1001, "1001"),
        # a folder more is what somebody who types it may well mean
        ("2026/01", "2026/01"), ("../2026", "../2026"),
        # Windows takes these off, and then looks for the file with them
        ("Acme Ltd.", "Acme Ltd"), ("Acme Ltd. /2026.", "Acme Ltd/2026"),
        # and these for a device: the file isn't there afterwards
        ("Con", "Con_"), ("lpt1", "lpt1_"), ("Console", "Console"),
        ("2026/aux", "2026/aux_"),
    ])
    def test_windows_can_not_hold_everything(self, value, name):
        assert filled("out/${c}", value) == f"out/{name}"
        assert filled("out/${c}/r.pdf", value) == f"out/{name}/r.pdf"
        # nor at the start: *Beta: West.csv* was an empty file Beta as well
        assert filled("${c}/r.pdf", value) == f"{name}/r.pdf"

    @pytest.mark.parametrize("system", [LINUX, MAC])
    @pytest.mark.parametrize("value", [
        "Beta: West", "2026-12-26 07:30", 'a*b?c"d<e>f|g', "Acme Ltd.",
        "Con", "two\nlines", r"a\b", "2026/01"])
    def test_elsewhere_the_file_keeps_its_name(self, system, value):
        """It is there from before, with a customer's rows or with what a
        Watch Folder has seen."""
        assert filled("out/${c}", value, system=system) == f"out/{value}"
        assert filled("${c}.csv", value, system=system) == f"{value}.csv"

    @pytest.mark.parametrize("system", [WINDOWS, LINUX, MAC])
    def test_no_system_takes_this_one(self, system):
        assert filled("out/${c}.csv", "a\0b", system=system) == "out/a-b.csv"

    @pytest.mark.parametrize("value, windows_10", [
        ("COM1", "COM1_"), ("Aux. power", "Aux_. power"), ("xNUL", "xNUL")])
    def test_a_device_with_an_ending_is_one_before_windows_11(
            self, value, windows_10):
        """From there on `COM1.csv` is a file like any other, and it may have
        been there for long."""
        for saves in (True, False):
            assert filled("out/${c}.csv", value, saves=saves) \
                == f"out/{value}.csv"
            assert filled("out/${c}.csv", value, system=WINDOWS_10,
                          saves=saves) == f"out/{windows_10}.csv"

    @pytest.mark.parametrize("value", ["2026-*", "data/2026-?.csv", "*"])
    def test_a_pattern_stays_where_a_step_reads(self, value):
        """flograph's own readers take one, and glob in somebody's own step."""
        for system in (WINDOWS, WINDOWS_10, LINUX):
            assert filled("in/${c}", value, system=system, saves=False) \
                == f"in/{value}"
        name = value.replace("*", "-").replace("?", "-")
        assert filled("in/${c}", value) == f"in/{name}"
        # a cell of a table is the name of one file
        assert filled("in/${c}", "a: *?", {"c"}, saves=False) == "in/a- --"

    @pytest.mark.parametrize("system", [WINDOWS, LINUX, MAC])
    @pytest.mark.parametrize("value, name", [
        ("Fjord A/S", "Fjord A-S"), (r"a\b", "a-b"), ("..", "--"),
        ("24/12/2026", "24-12-2026")])
    def test_a_cell_of_a_table_is_a_name_and_no_folder(
            self, system, value, name):
        assert filled("out/${c}.pdf", value, {"c"}, system) \
            == f"out/{name}.pdf"
        # of that variable alone
        assert filled("out/${c}.pdf", value, {"d"}, system) != \
            f"out/{name}.pdf"

    @pytest.mark.parametrize("cells, saves", [
        ((), True), ((), False), ({"c"}, False)])
    @pytest.mark.parametrize("setting, value, whole", [
        ("${c}/r.pdf", r"C:\Reports: new.", r"C:\Reports: new./r.pdf"),
        (" ${c}/r.pdf", r"C:\Reports: new.", r" C:\Reports: new./r.pdf"),
        ("${none}${c}/r.pdf", "/home/a: b", "/home/a: b/r.pdf"),
        ("${c}/r.pdf", r"\\server\a.", r"\\server\a./r.pdf"),
        # a drive, but not a customer whose name begins like one
        ("${c}/r.pdf", "C:", "C:/r.pdf"),
        ("${c}.pdf", "A: first", "A- first.pdf"),
        # what is no file at all
        ("${c}", "https://a.example/x?at=07:30.", "https://a.example/x?at=07:30."),
        ("https://a.example/${c}?at=${c}", "07:30/", "https://a.example/07:30/?at=07:30/"),
        ("s3://sales/${c}.csv", "Beta: West", "s3://sales/Beta: West.csv"),
        ("${c}", "simplecache::s3://b/k*", "simplecache::s3://b/k*"),
        ("${c}", "a::b2::https://a.example/x?y", "a::b2::https://a.example/x?y"),
        ("${c}", "data:image/png;base64,AA/BB==", "data:image/png;base64,AA/BB=="),
        ("${c}.csv", "data: West, North", "data- West, North.csv"),
    ])
    def test_a_whole_path_or_an_address_is_left_alone(self, setting, value,
                                                      whole, cells, saves):
        assert filled(setting, value, cells, saves=saves) == whole

    @pytest.mark.parametrize("setting, value, name", [
        ("${c}.html", "C:", "C-.html"),
        ("${c}.html", "https://acme.example", "https---acme.example.html"),
        (" ${c}.html", "data:x,y", " data-x,y.html"),
        # but not what is a place
        ("${c}.html", "C:/Reports/Beta", "C:/Reports/Beta.html"),
        ("${c}.html", r"\\server\a", r"\\server\a.html"),
        ("s3://sales/${c}.csv", "C:", "s3://sales/C:.csv"),
        ("https://${c}/x", "a.example:80", "https://a.example:80/x"),
    ])
    def test_a_cell_to_save_to_may_look_like_one(self, setting, value, name):
        assert filled(setting, value, {"c"}) == name

    def test_so_is_what_somebody_typed(self):
        assert filled("../a: b./${env:DIR}/x: ${c}.pdf", "1") \
            == "../a: b./D-/a/x: 1.pdf"
        assert filled("in/${c} *.csv", "a*") == "in/a- *.csv"

    @pytest.mark.parametrize("system, longest", [
        (WINDOWS, "ü" * 251), (LINUX, "ü" * 125), (MAC, "ü" * 125)])
    def test_one_that_no_disk_has_room_for(self, system, longest):
        assert filled("a/${c}.pdf", longest, {"c"}, system) \
            == f"a/{longest}.pdf"
        with pytest.raises(VariableError, match=(
                rf"the name ü+… is too long for a file: it has "
                rf"{len(longest) + 5} characters. Use a shorter value in it")):
            filled("a/${c}.pdf", longest + "ü", {"c"}, system)
        folders = "/".join(["a folder of a year"] * 20)
        assert filled("a/${c}/x.pdf", folders, system=system) \
            == f"a/{folders}/x.pdf"
        # a step that reads can be given a picture as text
        assert filled("${c}", "iVBORw0K" * 99, system=system, saves=False) \
            == "iVBORw0K" * 99

    @pytest.mark.parametrize("step, param, a_file", [
        ("flograph.io.write_csv", "path", True),
        ("flograph.io.watch_folder", "seen_file", True),
        ("flograph.io.read_csv", "path", True),
        ("flograph.io.read_csv_folder", "path", True),
        ("flograph.viz.show_plot", "title", False),
    ])
    def test_reading_and_writing_steps_go_by_one_rule(
            self, registry, step, param, a_file):
        node = registry.instantiate(step)
        node.params[param] = "x ${c}"
        assert substitute_params(node, {"c": "a/b\0c"}, {}, {"c"})[param] \
            == ("x a-b-c" if a_file else "x a/b\0c")


@pytest.mark.parametrize("name", ["${customer} ${year}.csv",
                                  "${folder}/${customer} ${year}.csv"])
def test_a_step_finds_the_file_that_another_wrote(
        qtbot, registry, tmp_path, monkeypatch, name):
    """*Beta- West.csv* was written, and *Beta: West.csv* looked for. And a run
    knows which variables are cells: `Graph.row_variables`."""
    monkeypatch.chdir(tmp_path)
    graph = Graph()
    values = graph.add_node(registry.instantiate(VARIABLES))
    graph.set_param(values.id, "assignments", f"customer = Fjord A/S: West\n"
                                              f"year = 2026/01\n"
                                              f"folder = {tmp_path}")
    source = graph.add_node(registry.instantiate("flograph.util.constant"))
    graph.set_param(source.id, "value", "hello")
    write = graph.add_node(registry.instantiate("flograph.io.write_text"))
    read = graph.add_node(registry.instantiate("flograph.io.read_csv"))
    for node in (write, read):
        graph.set_param(node.id, "path", name)
    graph.connect(source.id, "value", write.id, "text")
    graph.connect(write.id, "flow", read.id, "flow")
    graph.row_variables = frozenset({"customer", "year"})
    engine = ExecutionEngine(graph)
    with qtbot.waitSignal(engine.run_finished, timeout=15000) as ran:
        engine.run_all()
    assert ran.args == [True], (write.status_message, read.status_message)
    assert list(engine.cache.outputs_for(read.id)["table"]) == ["hello"]
    assert [p.name for p in tmp_path.iterdir()] == [
        "Fjord A-S- West 2026-01.csv" if sys.platform == WINDOWS
        else "Fjord A-S: West 2026-01.csv"]


@pytest.mark.parametrize("system, one_file", [
    (WINDOWS, True), (MAC, True), (LINUX, False)])
def test_capitals_make_no_other_file_on_windows_and_a_mac(system, one_file):
    """Two rows, Acme and ACME, and one report for both on a Mac."""
    names = {file_names.key(name, system)
             for name in ("out/Acme.pdf", "out/ACME.pdf", "out/x/../Acme.pdf")}
    assert len(names) == (1 if one_file else 2)


def test_an_accent_is_kept_in_two_ways_and_a_mac_takes_them_for_one():
    one, other = ("out/" + unicodedata.normalize(form, "José") + ".pdf"
                  for form in ("NFC", "NFD"))
    assert one != other
    assert file_names.key(one, MAC) == file_names.key(other, MAC)
    for system in (WINDOWS, LINUX):         # two files
        assert file_names.key(one, system) != file_names.key(other, system)


@pytest.mark.parametrize("system", [WINDOWS, LINUX, MAC])
@pytest.mark.parametrize("cell", ["~", "~x", " ~x"])
def test_a_cell_is_not_the_folder_of_a_user(cell, system):
    """`~x.pdf` was C:\\Users\\x.pdf, and `~` was the user's own folder with
    .pdf behind it."""
    name = filled("${c}.pdf", cell, {"c"}, system)
    assert os.path.expanduser(name.strip()) == name == f"./{cell}.pdf"
    assert filled("out/${c}.pdf", cell, {"c"}, system) == f"out/{cell}.pdf"
    # typed into a Variables step it is the folder, as in any other setting
    assert filled("${c}/a.pdf", "~", system=system) == "~/a.pdf"


class TestTheEnding:

    @pytest.mark.parametrize("fmt, typed, name", [
        ("PDF", "report.PDF", "report.PDF"),
        ("HTML", "r.htm", "r.htm"),
        ("HTML", "{page}.html", "Q3- a-b.html"),
        ("Markdown", "notes.txt", "notes.txt"),
        # any other that somebody typed is kept as well: the file is read there
        ("HTML", "index.php", "index.php"),
        ("Markdown", "notes.wiki", "notes.wiki"),
        ("PDF", "r.html", "r.html"),
        # none of these is one
        ("PDF", "report", "report.pdf"),
        ("PDF", "St. Mary", "St. Mary.pdf"),
        ("HTML", "Sales 2026.09", "Sales 2026.09.html"),
        ("PDF", "Acme Ltd.", "Acme Ltd.pdf"),
        # the day a report is of ends its name, and not the page's title
        ("HTML", "r {date}", "r 2026-12-26.html"),
        ("HTML", "{page}", "Q3- a-b.html"),
    ])
    def test_it_is_added_unless_the_name_has_one(self, tmp_path, fmt, typed,
                                                 name):
        assert target_path(str(tmp_path / typed), fmt, "Q3: a/b.", "Overwrite",
                           datetime(2026, 12, 26)) == str(tmp_path / name)

    @pytest.mark.parametrize("fmt, value, name", [
        ("PDF", "St.Mary", "St.Mary.pdf"),
        ("HTML", "Acme.Co", "Acme.Co.html"),
        ("PDF", "Acme Ltd.", "Acme Ltd.pdf"),
        ("HTML", "sales.html", "sales.html"),
        ("PDF", "sales.html", "sales.html.pdf"),
        ("Markdown", "notes.txt", "notes.txt"),
    ])
    def test_what_ends_a_value_is_none(self, registry, fmt, value, name):
        node = registry.instantiate("flograph.io.save_report")

        def saved_to(setting):
            node.params["path"] = setting
            return target_path(substitute_params(node, {"c": value})["path"],
                               fmt, value, "Overwrite")
        assert saved_to("out/${c}") == f"out/{name}"
        assert saved_to("out/${c} ") == f"out/{name}"
        assert saved_to("out/{page}") == f"out/{name}"
        assert saved_to("out/${c}.php") == f"out/{value}.php"

    def test_what_a_value_is_with_the_ending_behind_it(self, registry):
        """`con` alone is no name, and `con.html` is. A name may be as long as
        its ending leaves it."""
        node = registry.instantiate("flograph.io.save_report")
        node.params["path"] = "out/${c}"

        def saved_to(value, fmt="HTML", system=WINDOWS):
            path = fill_path("out/${c}", {"c": value}, {}, {"c"}, True, True,
                             system=system)
            return target_path(path, fmt, "x", "Overwrite", system=system)
        assert saved_to("con") == "out/con.html"
        assert saved_to("con", system=WINDOWS_10) == "out/con_.html"
        assert saved_to("St.Mary.") == "out/St.Mary.html"
        assert saved_to("x" * 250) == f"out/{'x' * 250}.html"
        assert saved_to("x" * 252, "Markdown") == f"out/{'x' * 252}.md"
        assert saved_to("ü" * 125, system=LINUX) == f"out/{'ü' * 125}.html"
        with pytest.raises(ReportExportError, match=(
                "the name x+… is too long for a file: it has 256 characters")):
            saved_to("x" * 251)
        with pytest.raises(ReportExportError, match="too long"):
            saved_to("ü" * 126, system=LINUX)
        # the folders before it are names already
        path = fill_path("${c}", {"c": "aux/Acme. /r"}, {}, (), True, True,
                         system=WINDOWS)
        assert target_path(path, "PDF", "x", "Overwrite",
                           system=WINDOWS) == "aux_/Acme/r.pdf"

    @pytest.mark.parametrize("fmt, typed", [
        ("HTML", ""), ("HTML", ".html"), ("PDF", ".pdf"), ("Markdown", " "),
        ("HTML", ".php")])
    def test_a_folder_alone_is_no_name(self, tmp_path, fmt, typed):
        """`out/${customer}` for a blank customer saved a file `.html`."""
        with pytest.raises(ReportExportError, match="no file name"):
            target_path(f"{tmp_path}/{typed}", fmt, "x", "Overwrite")

    def test_what_windows_can_not_hold_is_typed_too(self):
        def saved_to(typed, system=WINDOWS):
            return target_path(typed, "PDF", "x", "Overwrite", system=system)
        assert saved_to(r"C:\out\Report: Q3?") == r"C:\out\Report- Q3-.pdf"
        assert saved_to("C:r") == "C:r.pdf"
        assert saved_to("out/B: West") == "out/B- West.pdf"
        assert saved_to("con") == "con.pdf"
        assert saved_to("con", WINDOWS_10) == "con_.pdf"
        assert saved_to("out/B: West?", LINUX) == "out/B: West?.pdf"
        assert saved_to("con", LINUX) == "con.pdf"


def test_a_pages_title_is_a_name_as_before():
    assert safe_name("Q3: Sales") == "Q3- Sales"
    assert safe_name(r" a\b/c. ") == "a-b-c"
    assert safe_name("") == safe_name(" . ") == "Report"
    assert file_names.from_value("..", slashes=True) == "--"
