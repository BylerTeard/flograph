"""Write Parquet with Partition by: the folders of a run take the places of
the last one's (`flograph.parquet_folders`)."""
import errno
import hashlib
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pandas as pd
import pytest

from flograph.core import compile_run
from tests.conftest import FakeContext

ROOT = Path(__file__).parents[1]


def in_a_process(code: str) -> subprocess.Popen:
    """Python code that has `write` and `SALES`, as another flograph."""
    return subprocess.Popen([sys.executable, "-c", """
import os
from flograph import parquet_folders
from tests.conftest import FakeContext
from tests.test_write_parquet import TestWriteParquetInFolders
SALES = TestWriteParquetInFolders.SALES
def write(table, path, engine, by):
    parquet_folders.write(FakeContext({}), table, path, {
        "index": False, "engine": engine, "partition_cols": by.split(", ")})
""" + code], cwd=ROOT, stderr=subprocess.PIPE, text=True, env={
        **os.environ, "PYTHONPATH": os.pathsep.join([
            str(ROOT / "src"), str(ROOT)])})


def cut_off(folder: Path, engine: str, moves: int, by: str = "month") -> None:
    """A run that writes a hundred times as much and ends, as in a power cut,
    after so many moves."""
    process = in_a_process(f"""
real, left = os.rename, [{moves}]
def rename(a, b):
    real(a, b)
    left[0] -= 1
    if not left[0]:
        os._exit(9)
os.rename = rename
write(SALES.assign(sold=SALES["sold"] * 100), r"{folder}", "{engine}", "{by}")
""")
    _, said = process.communicate(timeout=60)
    assert process.returncode == 9, said


class TestWriteParquetInFolders:
    """Partition by: a run takes the place of the last one, folder by folder,
    and leaves the folders of other values alone (flograph issue #172)."""

    SALES = pd.DataFrame({"month": [1, 1, 2], "shop": ["n", "s", "n"],
                          "sold": [1.0, 2.0, 3.0]})

    @pytest.fixture(params=["pyarrow", "fastparquet"])
    def engine(self, request):
        pytest.importorskip(request.param)
        return request.param

    @pytest.fixture
    def write(self, registry, tmp_path):
        run = compile_run(
            registry.get("flograph.io.write_parquet").source, "write")
        defaults = registry.get("flograph.io.write_parquet").default_params()

        def write(table, engine="auto", by="month", path=tmp_path / "sales",
                  **more):
            ctx = FakeContext({**defaults, "path": str(path), "engine": engine,
                               "partition_cols": by, **more})
            assert run(ctx, table) is table
            return ctx
        return write

    @staticmethod
    def held(folder):
        """Every file below it, and what is in it."""
        return {path.relative_to(folder).as_posix(): path.read_bytes()
                for path in folder.rglob("*") if path.is_file()}

    @staticmethod
    def sold(folder):
        """The total and the number of rows, however the folder is read."""
        found = set()
        for name in ("pyarrow", "fastparquet"):
            try:
                __import__(name)
            except ImportError:
                continue
            table = pd.read_parquet(folder, engine=name)
            found.add((float(table["sold"].sum()), len(table)))
        assert len(found) == 1, found
        return found.pop()

    @staticmethod
    def old(work, minutes):
        then = time.time() - 60 * minutes
        for folder in (work, work / "_old"):
            if folder.exists():
                os.utime(folder, (then, then))

    def test_three_runs_give_the_same_total(self, write, engine, tmp_path):
        said, totals = [], []
        for _ in range(3):
            ctx = write(self.SALES, engine)
            assert ctx.losses == []
            said.append(ctx.logs[-1].partition("by month: ")[2])
            totals.append(self.sold(tmp_path / "sales"))
        assert totals == [(6, 3)] * 3
        assert said == ["0 folders replaced, 2 new",
                        *["2 folders replaced, 0 new"] * 2]
        assert sorted(os.listdir(tmp_path / "sales")) == ["month=1", "month=2"]

    def test_another_month_stays_as_it_is(self, write, engine, tmp_path):
        folder = tmp_path / "sales"
        write(self.SALES, engine)
        january = self.held(folder / "month=1")
        ctx = write(pd.DataFrame({"month": [2, 3], "shop": ["s", "s"],
                                  "sold": [10.0, 20.0]}), engine)
        assert self.held(folder / "month=1") == january
        assert self.sold(folder) == (33, 4)
        assert ctx.logs[-1].endswith(": 1 folder replaced, 1 new")

    def test_two_columns(self, write, engine, tmp_path):
        """Only the folder of both values goes, not all of the month."""
        folder = tmp_path / "sales"
        write(self.SALES, engine, by="month, shop")
        before = self.held(folder)
        write(self.SALES.head(1).assign(sold=100.0), engine, by="month, shop")
        after = self.held(folder)
        for other in ("month=1/shop=s", "month=2/shop=n"):
            assert self.held(folder / other)
            assert {k: v for k, v in after.items() if k.startswith(other)} == {
                k: v for k, v in before.items() if k.startswith(other)}
        assert self.sold(folder) == (105, 3)

    def test_one_library_after_the_other(self, write, tmp_path):
        """fastparquet keeps a list of the files in the folder, which would
        name files that are gone, or hide the months of other runs."""
        pytest.importorskip("pyarrow")
        pytest.importorskip("fastparquet")
        folder = tmp_path / "sales"
        self.SALES.to_parquet(folder, engine="fastparquet", index=False,
                              partition_cols=["month"])
        assert (folder / "_metadata").exists()
        for engine in ("pyarrow", "fastparquet", "pyarrow"):
            write(self.SALES[self.SALES["month"] == 1], engine)
            assert self.sold(folder) == (6, 3)

    def test_a_folder_that_grew_before(self, write, tmp_path):
        """What an earlier version left: the next run puts right the months
        that it writes, and only those."""
        pytest.importorskip("pyarrow")
        folder = tmp_path / "sales"
        for _ in range(3):
            self.SALES.to_parquet(folder, engine="pyarrow", index=False,
                                  partition_cols=["month"])
        assert self.sold(folder) == (18, 9)
        ctx = write(self.SALES[self.SALES["month"] == 1])
        assert self.sold(folder) == (3 + 9, 2 + 3)
        assert "1 folder has 2 rows now and had 6, because" in ctx.losses[0]
        assert write(self.SALES).losses[0].endswith("such as month=2")
        assert self.sold(folder) == (6, 3)
        assert write(self.SALES).losses == []

    @pytest.mark.parametrize("without", ["", "pyarrow"])
    def test_rows_that_were_to_be_added(self, write, engine, tmp_path, without,
                                        monkeypatch):
        """Somebody can have built on that: a few new rows each day, under one
        month. They are gone now, and not without a word."""
        if without == engine:
            pytest.skip("the library that writes can't be missing")
        write(self.SALES, engine)
        with monkeypatch.context() as patch:
            if without:
                patch.setitem(sys.modules, "pyarrow.parquet", None)
            ctx = write(self.SALES.head(1), engine)
        assert self.sold(tmp_path / "sales") == (4, 2)
        assert [said.partition(", because")[0] for said in ctx.losses] == [
            "1 folder has 1 row now and had 2"]
        # as many or more is what a day's update brings, and nothing to tell
        assert write(self.SALES, engine).losses == []

    def test_a_damaged_file_can_be_replaced(self, write, engine, tmp_path):
        write(self.SALES, engine)
        for file in (tmp_path / "sales" / "month=1").glob("*.parquet"):
            file.write_bytes(b"half a file")
        assert write(self.SALES, engine).losses == []
        assert self.sold(tmp_path / "sales") == (6, 3)

    def test_rows_with_nothing_in_the_column(self, write, engine, tmp_path):
        table = self.SALES.assign(shop=["n", None, "s"])
        for _ in range(2):
            ctx = write(table, engine, by="shop")
            if engine == "pyarrow":     # a folder of their own
                from pyarrow import dataset
                assert dataset.dataset(
                    tmp_path / "sales").to_table()["sold"].to_pylist() \
                    == [2, 1, 3]
                assert ctx.losses == []
            else:
                assert self.sold(tmp_path / "sales") == (4, 2)
                assert ctx.losses[0].startswith("1 of 3 rows were not written")

    def test_a_category_and_an_index_of_that_name(self, write, engine,
                                                  tmp_path):
        """A category that no row has gets no folder."""
        table = self.SALES.assign(shop=pd.Categorical(
            self.SALES["shop"], categories=["n", "s", "none"]))
        if engine == "pyarrow":     # fastparquet can't tell the two apart
            table.index = pd.Index([7, 8, 9], name="shop")
        for _ in range(2):
            write(table, engine, by="shop")
        assert sorted(os.listdir(tmp_path / "sales")) == ["shop=n", "shop=s"]
        assert self.sold(tmp_path / "sales") == (6, 3)

    def test_odd_characters(self, write, tmp_path):
        pytest.importorskip("pyarrow")
        shops = ["a/b", "a\\b", "a:b", "a?*", "a=b", "a%2Fb", "", "\u00e9"]
        table = pd.DataFrame({"shop": shops, "sold": 1.0})
        for _ in range(2):
            write(table, by="shop")
        assert len(os.listdir(tmp_path / "sales")) == len(shops)
        assert self.sold(tmp_path / "sales") == (len(shops), len(shops))

    def test_fastparquet_and_a_slash(self, write, tmp_path):
        """It would make a folder in a folder, of which nobody can tell what
        belongs to a, to a/b and to a/c."""
        pytest.importorskip("fastparquet")
        write(self.SALES, "fastparquet", by="shop")
        before = self.held(tmp_path / "sales")
        with pytest.raises(ValueError, match="such as 'a/b' in 'shop'"):
            write(self.SALES.assign(shop=["n", "a/b", "a"]), "fastparquet",
                  by="shop")
        assert self.held(tmp_path / "sales") == before

    @pytest.mark.parametrize("second", [["north"], ["North", "north"]])
    def test_two_spellings(self, write, engine, tmp_path, second):
        """One folder to Windows: neither may take the other's place."""
        folder = tmp_path / "sales"
        write(pd.DataFrame({"shop": ["North"], "sold": [1.0]}), engine,
              by="shop")
        before = self.held(folder)
        table = pd.DataFrame({"shop": second, "sold": 5.0})
        if (folder / "SHOP=north").exists():
            with pytest.raises(ValueError, match="only in capital letters"):
                write(table, engine, by="shop")
            assert self.held(folder) == before
        else:
            write(table, engine, by="shop")
            assert self.sold(folder)[0] == {1: 6, 2: 10}[len(second)]

    def test_two_spellings_a_level_up(self, write, engine, tmp_path):
        """Two folders for two rows, but both of them below the same one."""
        folder = tmp_path / "sales"
        write(pd.DataFrame({"shop": ["North"], "month": [2], "sold": [1.0]}),
              engine, by="shop, month")
        if not (folder / "SHOP=north").exists():
            pytest.skip("a folder for each spelling here")
        before = self.held(folder)
        with pytest.raises(ValueError, match="only in capital letters"):
            write(pd.DataFrame({"shop": ["North", "north"], "month": [1, 2],
                                "sold": 5.0}), engine, by="shop, month")
        assert self.held(folder) == before

    def test_no_rows(self, write, engine, tmp_path):
        write(self.SALES, engine)
        before = self.held(tmp_path / "sales")
        ctx = write(self.SALES.head(0), engine)
        assert self.held(tmp_path / "sales") == before
        assert ctx.logs[-1].endswith(
            "nothing to write, so the folder is as it was")

    def test_a_write_that_fails_halfway(self, write, engine, tmp_path,
                                        monkeypatch):
        folder = tmp_path / "sales"
        write(self.SALES, engine)
        before = self.held(folder)
        real = pd.DataFrame.to_parquet

        def full(table, path, **how):
            real(table.head(1), path, **how)
            raise OSError(errno.ENOSPC, "No space left on device")
        monkeypatch.setattr(pd.DataFrame, "to_parquet", full)
        with pytest.raises(OSError, match="No space left"):
            write(self.SALES.assign(sold=100.0), engine)
        assert self.held(folder) == before

    @pytest.mark.parametrize("stuck", ["old", "new"])
    def test_a_folder_that_can_not_be_replaced(self, write, engine, tmp_path,
                                               monkeypatch, stuck):
        """Each month is either as it was or as it is now, and the message
        says how many are which."""
        folder = tmp_path / "sales"
        write(self.SALES, engine)
        real = os.rename

        def rename(src, dst):
            if str(src if stuck == "old" else dst) == str(
                    folder / "month=2") and "_old" not in str(src):
                raise OSError(errno.EIO, "Input/output error")
            real(src, dst)
        monkeypatch.setattr(os, "rename", rename)
        with pytest.raises(RuntimeError, match="1 of 2 folders have the new"):
            write(self.SALES.assign(sold=100.0), engine)
        assert self.sold(folder) == (200 + 3, 3)
        assert sorted(os.listdir(folder)) == ["month=1", "month=2"]
        monkeypatch.undo()
        write(self.SALES.assign(sold=100.0), engine)
        assert self.sold(folder) == (300, 3)

    @pytest.mark.parametrize("error", [
        OSError(errno.EIO, "Input/output error"), MemoryError()])
    def test_old_rows_that_can_not_be_put_back(self, write, engine, tmp_path,
                                               monkeypatch, error):
        """The working folder then holds the only copy: it stays, the message
        says where it is, and the next run puts them back."""
        folder = tmp_path / "sales"
        write(self.SALES, engine)
        before = self.held(folder / "month=2")
        real = os.rename

        def rename(src, dst):
            if str(dst) == str(folder / "month=2"):
                raise error
            real(src, dst)
        monkeypatch.setattr(os, "rename", rename)
        with pytest.raises((RuntimeError, MemoryError)) as said:
            write(self.SALES.assign(sold=100.0), engine)
        monkeypatch.undo()
        [left] = folder.glob("_flograph-*/_old/*/month=2")
        assert self.held(left) == before
        if isinstance(error, OSError):
            assert f"its old rows are in {left}" in str(said.value)

        ctx = write(self.SALES[self.SALES["month"] == 1], engine)
        assert self.held(folder / "month=2") == before
        assert ctx.logs[0] == ("put back first, after a run that was cut off: "
                               "month=2")
        assert sorted(os.listdir(folder)) == ["month=1", "month=2"]

    def test_a_scanner_that_looks_in_for_a_moment(self, write, tmp_path,
                                                  monkeypatch):
        write(self.SALES)
        real, refused = os.rename, []

        def rename(src, dst):
            if len(refused) < 4:
                refused.append(src)
                raise PermissionError(errno.EACCES, "Access is denied")
            real(src, dst)
        monkeypatch.setattr(os, "rename", rename)
        write(self.SALES)
        assert len(refused) == 4
        assert self.sold(tmp_path / "sales") == (6, 3)

    def test_what_a_run_left_that_was_cut_off(self, write, tmp_path):
        """pandas passes over such a folder, other programs count it in."""
        pytest.importorskip("pyarrow")
        folder = tmp_path / "sales"
        write(self.SALES)
        for name, hours in (("_flograph-0a1b2c", 13), ("_flograph-3d4e5f", 1),
                            ("_flograph-notes", 99)):
            self.SALES.to_parquet(folder / name, partition_cols=["month"])
            self.old(folder / name, minutes=60 * hours)
        write(self.SALES)
        # the second may be a run of another flograph that is still going
        assert sorted(os.listdir(folder)) == [
            "_flograph-3d4e5f", "_flograph-notes", "month=1", "month=2"]

    def test_an_address(self, write, tmp_path):
        """Such as s3://, where no folder can be renamed."""
        pytest.importorskip("pyarrow")
        for _ in range(3):
            write(self.SALES, path=(tmp_path / "sales").as_uri())
        write(self.SALES[self.SALES["month"] == 2],
              path=(tmp_path / "sales").as_uri())
        assert self.sold(tmp_path / "sales") == (6, 3)

    @pytest.mark.parametrize("values", [
        ["New York", "a+b"], [1.0, 2.5], [True, False], [1e16, 3e16]])
    def test_the_other_library_has_another_name_for_it(self, write, tmp_path,
                                                       values):
        """k=1 and k=1.0, k=New York and k=New%20York."""
        pytest.importorskip("pyarrow")
        pytest.importorskip("fastparquet")
        table = pd.DataFrame({"k": values, "sold": 1.0})
        for engine in ("pyarrow", "fastparquet", "pyarrow"):
            ctx = write(table, engine, by="k")
            assert self.sold(tmp_path / "sales") == (2, 2)
        assert "2 folders replaced, 0 new" in ctx.logs[-1]

    def test_a_date_however_finely_it_is_counted(self, write, tmp_path):
        pytest.importorskip("pyarrow")
        days = pd.to_datetime(["2026-01-01", "2026-01-02"])
        for held in (days.astype("datetime64[ns]"), ["2026-01-01", "2026-01-02"],
                     days.astype("datetime64[us]"), days.astype("datetime64[s]"),
                     [day.date() for day in days]):
            ctx = write(pd.DataFrame({"day": held, "sold": 1.0}), by="day")
            assert len(os.listdir(tmp_path / "sales")) == 2
        assert ctx.logs[-1].endswith(": 2 folders replaced, 0 new")
        assert self.sold(tmp_path / "sales") == (2, 2)

    def test_a_number_that_turns_into_a_fraction(self, write, tmp_path):
        """A month column with a blank in it holds 1.0 where it held 1."""
        pytest.importorskip("fastparquet")
        write(self.SALES, "fastparquet")
        ctx = write(self.SALES.assign(month=[1, None, 2]), "fastparquet")
        assert sorted(os.listdir(tmp_path / "sales")) == ["month=1.0",
                                                          "month=2.0"]
        assert "wrote 2 rows" in ctx.logs[-1]
        assert ctx.logs[-1].endswith(": 2 folders replaced, 0 new")

    def test_a_folder_level_up_under_another_name(self, write, tmp_path):
        pytest.importorskip("fastparquet")
        two = self.SALES.assign(month=[1.0, 1.0, 2.0])
        write(self.SALES, "fastparquet", by="month, shop")
        write(two.head(1), "fastparquet", by="month, shop")
        folder = tmp_path / "sales"
        assert sorted(os.listdir(folder)) == ["month=1", "month=1.0", "month=2"]
        assert os.listdir(folder / "month=1") == ["shop=s"]     # not written
        write(two, "fastparquet", by="month, shop")
        assert sorted(os.listdir(folder)) == ["month=1.0", "month=2.0"]

    def test_texts_that_look_like_one_number(self, write, engine, tmp_path):
        """Versions 1.1 and 1.10, codes 1 and 01."""
        for text in ("1.1", "1.10", "1", "01"):
            write(pd.DataFrame({"code": [text], "sold": [1.0]}), engine,
                  by="code")
        assert len(os.listdir(tmp_path / "sales")) == 4

    def test_divided_by_other_columns(self, write, engine, tmp_path):
        """Beside each other they hold each row twice, or can't be read."""
        folder = tmp_path / "sales"
        write(self.SALES, engine)
        before = self.held(folder)
        for by in ("shop", "month, shop"):
            with pytest.raises(ValueError, match="already divided another way"
                                                 ".* it has month=1"):
                write(self.SALES, engine, by=by)
        assert self.held(folder) == before
        other = tmp_path / "other"
        write(self.SALES, engine, by="month, shop", path=other)
        with pytest.raises(ValueError, match="already divided another way"):
            write(self.SALES, engine, path=other)

    def test_folders_that_are_not_ours(self, write, engine, tmp_path):
        folder = tmp_path / "sales"
        (folder / "a=b").mkdir(parents=True)
        (folder / "notes").mkdir()
        (folder / "readme.txt").write_text("x")
        self.SALES.to_parquet(folder / "notes" / "copy.parquet")
        write(self.SALES, engine)
        write(self.SALES, engine)
        assert sorted(os.listdir(folder)) == ["a=b", "month=1", "month=2",
                                              "notes", "readme.txt"]

    def test_a_heading_with_a_slash(self, write, engine, tmp_path):
        """It makes two folder levels, the first without a value, or one,
        with %2F in its name: that depends on the library and its version."""
        table = self.SALES.rename(columns={"month": "Month/Year"})
        for _ in range(2):
            write(table, engine, by="Month/Year")
        folder = tmp_path / "sales"
        assert len(self.held(folder)) == 2
        # what the other way leaves, after an update
        other = ("Month%2FYear=1" if (folder / "Month").exists()
                 else "Month/Year=1")
        (folder / other).mkdir(parents=True)
        (folder / other / "x.parquet").write_bytes(b"x")
        with pytest.raises(ValueError, match="already divided another way"):
            write(table, engine, by="Month/Year")

    def test_the_home_folder(self, write, engine, tmp_path, monkeypatch):
        for name in ("HOME", "USERPROFILE"):
            monkeypatch.setenv(name, str(tmp_path / "home"))
        monkeypatch.chdir(tmp_path)
        for _ in range(2):
            write(self.SALES, engine, path="~/sales")
        assert self.sold(tmp_path / "home" / "sales") == (6, 3)
        assert os.listdir(tmp_path) == ["home"]

    def test_a_drive_and_two_slashes(self, write, engine, tmp_path,
                                     monkeypatch):
        """What `${folder}/sales` gives with folder at C:/. Not an address:
        there the old files would go first."""
        from flograph import parquet_folders
        assert not parquet_folders._ADDRESS.match("C://sales")
        for address in ("s3://bucket/sales", "file:///sales", "gs://b",
                        "simplecache::s3://bucket/sales"):
            assert parquet_folders._ADDRESS.match(address)
        path = str(tmp_path / "sales").replace("\\", "/")
        write(self.SALES, engine, path=path.replace("/", "//", 1)
              if os.name == "nt" else path)
        assert sorted(os.listdir(tmp_path / "sales")) == ["month=1", "month=2"]

    def test_old_files_that_are_read_only(self, write, engine, tmp_path):
        folder = tmp_path / "sales"
        write(self.SALES, engine)
        for file in folder.rglob("*.parquet"):
            file.chmod(0o444)
        ctx = write(self.SALES, engine)
        assert ctx.losses == []
        assert sorted(os.listdir(folder)) == ["month=1", "month=2"]

    def test_old_files_that_can_not_be_deleted(self, write, engine, tmp_path,
                                               monkeypatch):
        """All is written by then, so the step has done what it is for."""
        from flograph import parquet_folders
        write(self.SALES, engine)
        monkeypatch.setattr(parquet_folders.shutil, "rmtree",
                            lambda *a, **k: None)
        ctx = write(self.SALES, engine)
        assert "delete this folder: " in ctx.losses[0]

    def test_a_reader_passes_over_what_is_half_done(self, write, tmp_path):
        from flograph import folders
        folder = tmp_path / "sales"
        write(self.SALES)
        self.SALES.to_parquet(folder / "_flograph-0a1b2c",
                              partition_cols=["month"])
        found = folders.search(str(folder), [".parquet"], recursive=True)
        assert len(found) == 2 and not any("_flograph" in f for f in found)

    @pytest.mark.parametrize("engine_of_the_cut", ["pyarrow", "fastparquet"])
    @pytest.mark.parametrize("moves", [1, 2, 3, 4])
    def test_a_run_that_is_cut_off_at_any_move(self, write, tmp_path, moves,
                                               engine_of_the_cut):
        """Out of its place, in its place, for each of two months. The next
        run may be for one month only, and leaves the other right."""
        for engine in ("pyarrow", "fastparquet"):
            pytest.importorskip(engine)
        folder = tmp_path / "sales"
        write(self.SALES, "pyarrow")
        cut_off(folder, engine_of_the_cut, moves)
        assert list(folder.glob("_flograph-*"))
        ctx = write(self.SALES[self.SALES["month"] == 1], "pyarrow")
        assert len(os.listdir(folder)) == 2
        read = pd.concat(map(pd.read_parquet, map(str, folder.iterdir())))
        assert sorted(read["sold"]) == [1, 2, 3 if moves < 4 else 300]
        assert any("put back" in line for line in ctx.logs) == (moves in (1, 3))

    def test_what_somebody_deletes_after_that_stays_away(self, write, tmp_path):
        """Its new rows were in their place, so the old ones are done with."""
        pytest.importorskip("pyarrow")
        folder = tmp_path / "sales"
        write(self.SALES)
        cut_off(folder, "pyarrow", 4)
        shutil.rmtree(folder / "month=2")
        write(self.SALES[self.SALES["month"] == 1])
        assert os.listdir(folder) == ["month=1"]

    def test_the_folder_of_a_run_that_is_going_is_left_alone(self, write,
                                                             tmp_path):
        """However long it takes. Once it has ended it is not."""
        from flograph.core import turns
        folder = tmp_path / "sales"
        write(self.SALES)
        cut_off(folder, "pyarrow", 1)
        [work] = folder.glob("_flograph-*")
        _, busy = turns.claim(work / "_busy")
        self.old(work, minutes=99 * 60)
        february = self.SALES[self.SALES["month"] == 2]
        ctx = write(february)
        assert sorted(os.listdir(folder)) == [work.name, "month=2"]
        busy.close()
        ctx = write(february)
        assert "put back" in ctx.logs[0]
        assert sorted(os.listdir(folder)) == ["month=1", "month=2"]

    def test_no_other_run_takes_it_for_one_that_has_ended(
            self, write, engine, tmp_path, monkeypatch):
        """Between making its folder and saying that it is going."""
        from flograph import parquet_folders
        alone, claimed = [], []
        real, claim = parquet_folders.turns.alone_on_this_pc, (
            parquet_folders.turns.claim)

        @contextmanager
        def alone_on_this_pc(path, ctx):
            with real(path, ctx):
                alone.append(path)
                yield
                alone.pop()

        def noted(path):
            if path.endswith("_busy"):
                claimed.append(bool(alone))
            return claim(path)
        monkeypatch.setattr(parquet_folders.turns, "alone_on_this_pc",
                            alone_on_this_pc)
        monkeypatch.setattr(parquet_folders.turns, "claim", noted)
        write(self.SALES, engine)
        assert claimed == [True]

    @pytest.mark.parametrize("stuck", ["_old", "month=2", "_metadata"])
    def test_what_is_left_of_a_run_is_cleared_up_by_the_next(
            self, write, tmp_path, monkeypatch, stuck):
        """Another program has one of its files open. The one that says that
        the run has ended goes last, or it would lie there for half a day."""
        from flograph import parquet_folders
        pytest.importorskip("fastparquet")
        folder = tmp_path / "sales"
        cut_off(folder, "fastparquet", 1)
        (folder / "_metadata").unlink(missing_ok=True)
        delete = parquet_folders._delete
        monkeypatch.setattr(
            parquet_folders, "_delete",
            lambda there: Path(there).name == stuck or delete(there))
        [work] = folder.glob("_flograph-*")
        (work / "_old").mkdir(exist_ok=True)
        assert (work / stuck).exists()
        write(self.SALES, "fastparquet")
        assert sorted(os.listdir(work)) == sorted(["_busy", stuck])
        monkeypatch.undo()
        write(self.SALES, "fastparquet")
        assert not work.exists()

    def test_the_newest_of_two_that_were_cut_off(self, write, tmp_path):
        """By another PC, on a disk that knows no locks."""
        folder = tmp_path / "sales"
        write(self.SALES)
        for work, sold, hours in (("_flograph-aaaaaa", 5.0, 30),
                                  ("_flograph-bbbbbb", 7.0, 20)):
            self.SALES.assign(sold=sold).to_parquet(
                folder / work, partition_cols=["month"])
            aside = folder / work / "_old" / hashlib.sha1(
                b"month=2").hexdigest()[:8]
            aside.mkdir(parents=True)
            shutil.copytree(folder / work / "month=2", aside / "month=2")
            self.old(folder / work, minutes=60 * hours)
        shutil.rmtree(folder / "month=2")
        write(self.SALES[self.SALES["month"] == 1])
        assert sorted(os.listdir(folder)) == ["month=1", "month=2"]
        assert list(pd.read_parquet(folder / "month=2")["sold"]) == [7.0]

    @pytest.mark.parametrize("before, now", [
        ("month, shop", "month"), ("month", "month, shop")])
    def test_cut_off_and_then_divided_another_way(self, write, tmp_path,
                                                  before, now):
        folder = tmp_path / "sales"
        write(self.SALES, by=before)
        held = self.held(folder)
        cut_off(folder, "pyarrow", 1, by=before)
        with pytest.raises(ValueError, match="already divided another way"):
            write(self.SALES, by=now)
        assert self.held(folder) == held

    @pytest.mark.parametrize("engine, values", [
        ("pyarrow", [-0.0, 0.0, 5.0]), ("fastparquet", [-0.0, 0.0, 5.0]),
        ("pyarrow", ["2024-01-01", "2024-01-01 00:00:00", "x"]),
        ("pyarrow", ["2024-01-01T09:00+00:00", "2024-01-01T10:00+01:00", "x"]),
        ("fastparquet", ["a%20b", "a b", "x"])])
    def test_two_values_that_stand_for_the_same(self, write, tmp_path, engine,
                                                values):
        """Of one run, so neither is the other's old rows."""
        pytest.importorskip(engine)
        table = pd.DataFrame({"k": values, "sold": [1.0, 2.0, 4.0]})
        for _ in range(3):
            write(table, engine, by="k")
            files = list((tmp_path / "sales").rglob("*.parquet"))
            assert sorted(v for f in files for v in
                          pd.read_parquet(str(f))["sold"]) == [1, 2, 4]

    def test_a_short_number(self, write, tmp_path):
        """0.1 to one library is 0.10000000149011612 to the other."""
        table = pd.DataFrame({"k": pd.Series([0.1, 0.7], dtype="float32"),
                              "sold": 1.0})
        for engine in ("pyarrow", "fastparquet", "pyarrow"):
            pytest.importorskip(engine)
            write(table, engine, by="k")
            assert len(os.listdir(tmp_path / "sales")) in (2, 4)  # and lists
            assert self.sold(tmp_path / "sales") == (2, 2)

    def test_a_list_of_files_that_is_read_only(self, write, tmp_path):
        pytest.importorskip("fastparquet")
        folder = tmp_path / "sales"
        self.SALES.to_parquet(folder, partition_cols=["month"],
                              engine="fastparquet")
        (folder / "_metadata").chmod(0o444)
        write(self.SALES)
        assert sorted(os.listdir(folder)) == ["month=1", "month=2"]

    @pytest.mark.parametrize("heading", ["a/b", "a//b", "/x", "x/"])
    def test_a_heading_with_a_slash_can_be_written_again(self, write, engine,
                                                         tmp_path, heading):
        table = pd.DataFrame({heading: [1, 2], "sold": [1.0, 2.0]})
        write(table, engine, by=heading)
        ctx = write(table, engine, by=heading)
        assert ctx.logs[-1].endswith(": 2 folders replaced, 0 new")

    def test_fastparquet_at_an_address_says_what_it_hides(self, write):
        """There it lists the files of the last run only, and reads no more."""
        pytest.importorskip("fastparquet")
        said = []
        for month in (1, 2):
            said.append(write(self.SALES[self.SALES["month"] == month],
                              "fastparquet", path="memory://hides/sales")
                        .losses)
        assert said[0] == []
        assert "no longer finds what earlier runs wrote" in said[1][0]

    def test_a_file_where_a_folder_has_to_go(self, write, engine, tmp_path):
        folder = tmp_path / "sales"
        folder.mkdir()
        (folder / "month=1").write_text("mine")
        with pytest.raises(ValueError, match="month=1 is a file"):
            write(self.SALES, engine)
        assert (folder / "month=1").read_text() == "mine"

    def test_two_programs_at_once(self, tmp_path):
        """The window, and a run on a schedule. Each says how it went."""
        pytest.importorskip("pyarrow")
        folder = tmp_path / "sales"
        both = [in_a_process(f"""
for _ in range(12):
    write(SALES.assign(sold={sold}), r"{folder}", "pyarrow", "month")
""") for sold in (1.0, 2.0)]
        for process in both:
            _, said = process.communicate(timeout=120)
            assert process.returncode == 0, said
        assert sorted(os.listdir(folder)) == ["month=1", "month=2"]
        assert len(pd.read_parquet(folder)) == 3

    @pytest.mark.skipif(os.name != "nt", reason="Windows drops it")
    def test_a_space_at_the_end(self, write, engine, tmp_path):
        table = pd.DataFrame({"shop": ["a ", "b"], "sold": 1.0})
        if engine == "fastparquet":
            with pytest.raises(ValueError, match="with a space at its end, such "
                                                 "as 'a ' in 'shop'"):
                write(table, engine, by="shop")
        for _ in range(2):
            write(table, by="shop", path=f"{tmp_path / 'sales'} ")
        assert set(pd.read_parquet(tmp_path / "sales")["shop"]) == {"a ", "b"}

    def test_a_dot_at_the_end(self, write, tmp_path):
        """Windows has no folder of that name, so it is read back without."""
        pytest.importorskip("pyarrow")
        table = pd.DataFrame({"shop": ["Acme Inc.", "Ltd"], "sold": 1.0})
        for _ in range(2):
            ctx = write(table, by="shop")
            read = pd.read_parquet(tmp_path / "sales")
            assert self.sold(tmp_path / "sales") == (2, 2)
        kept = "Acme Inc." in set(read["shop"])
        assert kept == (ctx.losses == [])
        if not kept:
            assert ctx.losses[0].endswith("such as 'Acme Inc.'")
