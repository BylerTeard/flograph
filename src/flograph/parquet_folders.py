"""Write Parquet's folders: one for each value, each in the place of the last.

A run writes all its folders into one of its own first (`_flograph-1a2b3c`),
so a write that fails has touched nothing, and then moves them to their places
one by one. That folder is inside the target because files keep the
permissions of the place they were made in.

One value can have two names. 1.0 is `month=1` to pyarrow and `month=1.0` to
fastparquet, and a date's name says how finely its column counts. So a folder
is replaced by what its name stands for, however it is spelled: otherwise the
rows of that value would be there twice.

The old rows are moved aside and deleted last, so that the next run can put
back what a run left aside that was ended between two moves.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import time
import uuid
from contextlib import contextmanager, suppress
from decimal import Decimal
from typing import IO, Iterator, Optional
from urllib.parse import unquote

from flograph.core import turns
from flograph.folders import HALF_DONE

_BUSY = "_busy"
_OLD = "_old"

#: Two letters or more: `C://sales` is a folder.
_ADDRESS = re.compile(r"[A-Za-z][A-Za-z0-9+.-]+(::|://)")

_NUMBER = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?([eE][-+]?\d+)?")
_MOMENT = re.compile(r"\d{4}-\d\d-\d\d([ T]\d\d:\d\d(:\d\d(\.\d+)?)?"
                     r"(Z|[-+]\d\d:?\d\d)?)?")


def write(ctx, table, path: str, how: dict) -> tuple[int, str]:
    """Write `table` with `table.to_parquet(path, **how)`, where `how` has the
    `partition_cols` and the `engine`. Returns how many rows were written, and
    what became of the folders, for the log."""
    cols, engine = how["partition_cols"], how["engine"]
    address = _ADDRESS.match(path) is not None
    if engine == "fastparquet":
        _can_be_names(table, cols, r"[/\\]" if address or os.name != "nt"
                      else r'[/\\<>:"|?*]| $')
    if address:
        if engine == "pyarrow":     # nothing there can be moved
            how = {**how, "existing_data_behavior": "delete_matching"}
        hidden = engine == "fastparquet" and _is_there(path)
        table.to_parquet(path, **how)
        said = ""
        if hidden:
            ctx.lost(f"fastparquet no longer finds what earlier runs wrote to "
                     f"{path}: its list of the files there names only those of "
                     f"this run. Set Engine to pyarrow, which reads them all "
                     f"and replaces only the folders for the values in this "
                     f"table")
    else:
        said = _in_place(ctx, table, os.path.normpath(os.path.expanduser(path)),
                         how)
    blank = (int(table[cols].isna().any(axis=1).sum())
             if engine == "fastparquet" else 0)
    if blank:
        ctx.lost(f"{blank:,} of {len(table):,} rows were not written: they "
                 f"have nothing in {' or '.join(cols)}, and fastparquet makes "
                 f"no folder for that. To keep them, fill the blanks first, "
                 f"with Missing Values for instance.")
    return len(table) - blank, said


def _is_there(address: str) -> bool:
    import fsspec       # fastparquet comes with it

    files, folder = fsspec.core.url_to_fs(address)
    return files.exists(folder)


def _can_be_names(table, cols: list[str], bad: str) -> None:
    """fastparquet makes a folder of a value as it stands. With a slash in it
    that would be a folder in a folder, of which nobody can tell what belongs
    to a, to a/b and to a/c."""
    for col in cols:
        for value in table[col].dropna().unique():
            if found := re.search(bad, str(value)):
                where = "space at its end" if found[0] == " " else (
                    f"{found[0]} in it")
                raise ValueError(
                    f"fastparquet can't make a folder for a value with a "
                    f"{where}, such as '{value}' in '{col}'. Set Engine to "
                    f"pyarrow, or take it out of the values first.")


def _in_place(ctx, table, path: str, how: dict) -> str:
    cols = how["partition_cols"]
    if os.name == "nt":
        path = path.rstrip(" ")     # Windows makes the folder without it
    if os.path.isfile(path):
        raise ValueError(
            f"{path} is a file, and Partition by makes a folder of that "
            f"name. Choose another Output file, or move the file away.")
    os.makedirs(path, exist_ok=True)
    work = os.path.join(path, f"_flograph-{uuid.uuid4().hex[:6]}")
    busy = None
    try:
        with turns.alone_on_this_pc(path, ctx):     # nobody clears it up now
            os.mkdir(work)      # pyarrow makes none for a table without rows
            busy = _claim(work, ctx)
        table.to_parquet(work, **how)
        made = _with_files(work)
        if not made:
            return ": nothing to write, so the folder is as it was"
        levels = _levels(table, cols, made)
        with turns.alone_on_this_pc(path, ctx), _left_alone(path):
            _put_right(ctx, path, work)
            _stop_if_divided_otherwise(path, cols, levels)
            _stop_if_two_share_a_folder(table, cols, path, made, levels, how)
            ctx.check_cancelled()
            places = _places(path, levels, made)
            fewer = _fewer_rows(ctx, path, work, places)
            _forget_the_list(path)
            _take_places(path, work, places)
            _done_with(path, work, busy)
    finally:
        _done_with(path, work, busy)
    if os.path.isdir(work):
        ctx.lost(f"The files of the last run could not all be deleted. Some "
                 f"programs count their rows in, so delete this folder: {work}")
    _say_what_windows_drops(ctx, table, cols, levels)
    if fewer:
        had, now = (sum(rows[n] for rows in fewer) for n in (1, 2))
        ctx.lost(f"{len(fewer):,} folder{'s have' if fewer[1:] else ' has'} "
                 f"{now:,} row{'s' * (now != 1)} now and had {had:,}, because a "
                 f"run replaces the folders for the values in its table. That "
                 f"is right if earlier runs had added the same rows again. If "
                 f"each run was to add new ones, partition by the day as well, "
                 f"into another folder. It happened to folders such as "
                 f"{fewer[0][0]}")
    return _in_words(places)


@contextmanager
def _left_alone(path: str) -> Iterator[None]:
    try:
        yield
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"Another program changed {path} while the new files were put "
            f"there: {exc.filename} is gone. Run this step again.") from exc


def _fewer_rows(ctx, path: str, work: str, places: list[tuple[str, list[str]]]
                ) -> list[tuple[str, int, int]]:
    """`(folder, the rows it had, the rows it gets)` where those are fewer.
    Until 0.1.31 a run added its rows, and somebody may have built on that."""
    found = []
    for rel, olds in places:
        ctx.check_cancelled()
        had = [_rows_in(os.path.join(path, old)) for old in olds]
        now = _rows_in(os.path.join(work, rel)) if any(had) else None
        if now is not None and None not in had and sum(had) > now:
            found.append((rel, sum(had), now))
    return found


def _rows_in(folder: str) -> Optional[int]:
    """By the last few bytes of each file. None if one can't be read."""
    tables = [os.path.join(at, name) for at, _, files in os.walk(folder)
              for name in files if _is_table(name)]
    try:
        try:
            from pyarrow.parquet import read_metadata
        except ImportError:
            from fastparquet import ParquetFile
            return sum(ParquetFile(file).count() for file in tables)
        return sum(read_metadata(file).num_rows for file in tables)
    except Exception:       # each library has its own for a damaged file
        return None


def _in_words(places: list[tuple[str, list[str]]]) -> str:
    replaced = sum(bool(olds) for _, olds in places)
    said = (f": {replaced} folder{'s' * (replaced != 1)} replaced, "
            f"{len(places) - replaced} new")
    more = sum(len(olds) - 1 for _, olds in places if olds)
    if more:
        such = next(old for rel, olds in places if len(olds) > 1
                    for old in olds if old != rel)
        said += (f"; {more} more went that stood for the same value{'s' * (more != 1)} "
                 f"under another name, such as {such}")
    return said


# -- what a folder's name stands for ------------------------------------------

def _levels(table, cols: list[str], made: list[str]
            ) -> list[tuple[str, Optional[str]]]:
    """`(the heading, the sort of value that follows it)` for each folder
    level. A heading with a slash in it makes one level more in some versions
    of the libraries: that one has no value."""
    one_each = [(col, _sort_of(table[col])) for col in cols]
    names = made[0].split(os.sep)
    if len(names) == len(cols) and all(
            _value_in(name, col) is not None for name, col in zip(names, cols)):
        return one_each
    slash = r"[/\\]" if os.name == "nt" else "/"
    levels: list[tuple[str, Optional[str]]] = []
    for col, sort in one_each:
        *outer, last = re.split(slash, col)
        levels += [(part, None) for part in outer if part]
        levels.append((last, sort))
    return levels


def _value_in(name: str, heading: str) -> Optional[str]:
    """What a folder's name says after the heading, if that is its heading."""
    if name.startswith(f"{heading}="):
        return name[len(heading) + 1:]
    first, is_one, value = name.partition("=")
    return value if is_one and unquote(first) == heading else None


def _sort_of(column) -> str:
    from pandas.api import types

    if hasattr(column, "cat"):
        column = column.cat.categories.to_series()
    if types.is_bool_dtype(column.dtype):
        return "flag"
    if str(column.dtype).lower() in ("float32", "float16"):
        return "short number"       # 0.1 in one library, 0.10000000149 in the other
    if types.is_numeric_dtype(column.dtype):
        return "number"
    if types.is_datetime64_any_dtype(column.dtype):
        return "time"
    return {"boolean": "flag", "integer": "number", "floating": "number",
            "decimal": "number", "mixed-integer-float": "number",
            "date": "time", "datetime": "time", "datetime64": "time",
            }.get(types.infer_dtype(column, skipna=True), "text")


def _stands_for(value: str, sort: str):
    """The value of a folder name. 01 and 1 are two texts, and so are 1.10 and
    1.1; as numbers they are one. A date written out in a text column is the
    same day as in a column of dates."""
    import pandas as pd

    value = unquote(value)
    if sort == "flag" and value.lower() in ("true", "false"):
        return value.lower()
    if sort == "number" and _NUMBER.fullmatch(value):
        return Decimal(value)
    if sort == "short number" and _NUMBER.fullmatch(value):
        import numpy as np
        return float(np.float32(value))
    if sort in ("time", "text") and _MOMENT.fullmatch(value):
        try:
            when = pd.Timestamp(value)
        except ValueError:
            return value
        return (when.tz_convert("UTC") if when.tz else when).isoformat()
    return value


class _There:
    """The folders that are there, found by what their names stand for."""

    def __init__(self, path: str, levels):
        self.path, self.levels = path, levels
        self._listed: dict[str, dict] = {}

    def like(self, rel: str) -> list[str]:
        """Those that stand for the same values as `rel`, itself included, or
        for the same as the first levels of it."""
        found = [""]
        for depth, name in enumerate(rel.split(os.sep)):
            wanted = self._means(name, depth)
            found = [os.path.join(folder, other) for folder in found
                     for other in self._in(folder, depth).get(wanted, ())]
        return found

    def _in(self, folder: str, depth: int) -> dict:
        if folder not in self._listed:
            names: dict = {}
            with os.scandir(os.path.join(self.path, folder)) as entries:
                for entry in entries:
                    if entry.is_dir() and not HALF_DONE.fullmatch(entry.name):
                        names.setdefault(self._means(entry.name, depth),
                                         []).append(entry.name)
            self._listed[folder] = names
        return self._listed[folder]

    def _means(self, name: str, depth: int):
        heading, sort = self.levels[depth]
        value = _value_in(name, heading) if sort else None
        return name if value is None else (heading, _stands_for(value, sort))


def _places(path: str, levels, made: list[str]
            ) -> list[tuple[str, list[str]]]:
    """`(new folder, those it replaces)`. Two that this run made may stand for
    the same, as -0 and 0 do, or one day written in two ways: neither replaces
    the other, and what else stands for it goes with the first of them."""
    there = _There(path, levels)
    of_this_run = {os.path.normcase(rel): rel for rel in made}
    gone: set[str] = set()
    places = []
    for rel in made:
        olds = [old for old in there.like(rel) if old not in gone
                and of_this_run.get(os.path.normcase(old), rel) == rel]
        gone.update(olds)
        places.append((rel, olds))
    return places


# -- what can't be written ----------------------------------------------------

def _stop_if_divided_otherwise(path: str, cols: list[str], levels) -> None:
    """A folder for each month beside a folder for each region holds every row
    twice, and one divided further in some places can't be read at all."""
    other = next(_divided_otherwise(path, levels, 0), None)
    if other:
        raise ValueError(
            f"{path} is already divided another way than by {', '.join(cols)}: "
            f"it has {os.path.relpath(other, path)}. Its rows would be there "
            f"twice, or could not be read any more. Choose a new folder as "
            f"Output file, or empty this one first.")


def _divided_otherwise(folder: str, levels, depth: int) -> Iterator[str]:
    with os.scandir(folder) as entries:
        for entry in sorted(entries, key=lambda e: e.name):
            if HALF_DONE.fullmatch(entry.name):
                continue
            if entry.is_dir():
                if _fits(entry.name, levels, depth):
                    yield from _divided_otherwise(entry.path, levels, depth + 1)
                elif (("=" in entry.name
                       or _starts_a_heading(entry.name, levels, depth))
                      and _has_tables(entry.path)):
                    yield entry.path
            elif 0 < depth < len(levels) and _is_table(entry.name):
                yield entry.path


def _fits(name: str, levels, depth: int) -> bool:
    if depth == len(levels):
        return False
    heading, sort = levels[depth]
    if sort is None:
        return os.path.normcase(name) == os.path.normcase(heading)
    return _value_in(name, heading) is not None


def _is_table(name: str) -> bool:
    return name.lower().endswith((".parquet", ".parq"))


def _has_tables(folder: str) -> bool:
    return any(_is_table(name) for _, _, files in os.walk(folder)
               for name in files)


def _starts_a_heading(name: str, levels, depth: int) -> bool:
    """The first of the two levels that a heading with a slash can make, where
    this run made one of it."""
    return depth < len(levels) and levels[depth][0].startswith(f"{name}/")


def _stop_if_two_share_a_folder(table, cols, path, made, levels, how) -> None:
    """Stop where the rows of one value would take the place of another's:
    to Windows, shop=North and shop=north are one folder."""
    for rel in made:
        if os.path.isfile(there := os.path.join(path, rel)):
            raise ValueError(f"{there} is a file, and a folder has to go "
                             f"there. Move it away first.")
    keys = table[cols].reset_index(drop=True)
    if how["engine"] == "fastparquet":      # makes no folder for a blank
        keys = keys.dropna()
    ends = [n for n, (_, sort) in enumerate(levels, 1) if sort]
    too_few = any(
        keys.groupby(cols[:n], observed=True, dropna=False).ngroups
        > len({tuple(rel.split(os.sep)[:end]) for rel in made})
        for n, end in enumerate(ends, 1))
    there = _There(path, levels)
    such = next((rel for rel in made if _called_otherwise(rel, there)), None)
    if such or too_few:
        raise ValueError(
            f"Two values in {', '.join(cols)} differ only in capital letters, "
            f"or in a dot at the end, and this PC has one folder for both"
            f"{f', such as {such}' if such else ''}. The rows of one would be "
            f"lost, so nothing was written. Give them one spelling first, or "
            f"choose another Output file.")


def _called_otherwise(rel: str, there: _There) -> bool:
    """Whether a folder on the way to this one is there under a name that
    stands for something else."""
    parts = rel.split(os.sep)
    for n in range(1, len(parts) + 1):
        first = os.path.join(*parts[:n])
        if not os.path.lexists(os.path.join(there.path, first)):
            return False
        # another run may have made it since the names were listed
        if not any(os.path.normcase(name) == os.path.normcase(first)
                   for where in (there, _There(there.path, there.levels))
                   for name in where.like(first)):
            return True
    return False


def _say_what_windows_drops(ctx, table, cols, levels) -> None:
    if os.name != "nt":
        return
    for col, sort in zip(cols, [sort for _, sort in levels if sort]):
        short = [value for value in table[col].dropna().unique()
                 if str(value).endswith(".")] if sort == "text" else []
        if short:
            ctx.lost(f"Windows leaves a dot off the end of a folder's name, so "
                     f"{len(short):,} "
                     f"value{'s' * (len(short) != 1)} in '{col}' will be read "
                     f"back without it, and take the place of the same value "
                     f"without it that an earlier run wrote. If that matters, "
                     f"partition by another column. It happens to values such "
                     f"as '{short[0]}'")


# -- moving the folders -------------------------------------------------------

#
# In the working folder stand the new folders until each is moved to its place,
# `_old/<name made from the new one's>/...` with what had to make room for it,
# and a file that is locked for as long as the run is going. So whatever moment
# a run is cut off at, its folder says what happened: the old rows of a new
# folder that is still in it are waiting to be put back, the others are done
# with.

def _take_places(path: str, work: str,
                 places: list[tuple[str, list[str]]]) -> None:
    """Move each new folder to its place and those it replaces out of it."""
    for n, (rel, olds) in enumerate(places):
        try:
            _take_place(path, work, rel, olds)
        except OSError as exc:
            gone = [left for left, place in _waiting(path, work)
                    if not os.path.lexists(place)]
            raise RuntimeError(
                f"{os.path.join(path, rel)} can't be replaced: "
                f"{exc.strerror or exc}. {n} of {len(places)} folders have the "
                f"new rows, the others are as they were"
                + (f", but this one is gone from its place: its old rows are "
                   f"in {gone[0]}, and the next run puts them back"
                   if gone else "")
                + ". If a file in it is open in another program, close it "
                  "there. Then run this step again.") from exc
        for old in olds:
            _drop_empty(path, os.path.dirname(old))


def _take_place(path: str, work: str, rel: str, olds: list[str]) -> None:
    aside = os.path.join(work, _OLD, _name_for(rel))
    try:
        for old in olds:
            to = os.path.join(aside, old)
            os.makedirs(os.path.dirname(to), exist_ok=True)
            _patiently(os.rename, os.path.join(path, old), to)
        os.makedirs(os.path.dirname(os.path.join(path, rel)), exist_ok=True)
        _patiently(os.rename, os.path.join(work, rel), os.path.join(path, rel))
    except BaseException:
        for left, place in list(_waiting(path, work)):
            _put_back(left, place)
        raise


def _name_for(rel: str) -> str:
    return hashlib.sha1(rel.encode("utf-8", "surrogatepass")).hexdigest()[:8]


def _with_files(folder: str) -> list[str]:
    """The folders in this one with files in them, but for what was moved
    aside. What is in such a folder goes along with it."""
    found = []
    for at, folders, files in os.walk(folder):
        if at == folder:
            folders[:] = [name for name in folders if name != _OLD]
        elif files:
            found.append(os.path.relpath(at, folder))
            folders.clear()
    return sorted(found)


def _waiting(path: str, work: str) -> Iterator[tuple[str, str]]:
    """`(where it is, its place)` for each old folder that was moved aside for
    a new one that has not taken its place."""
    aside = os.path.join(work, _OLD)
    if os.path.isdir(aside):
        for rel in _with_files(work):
            olds = os.path.join(aside, _name_for(rel))
            for old in _with_files(olds):
                yield os.path.join(olds, old), os.path.join(path, old)


def _put_back(left: str, place: str) -> None:
    os.makedirs(os.path.dirname(place), exist_ok=True)
    _patiently(os.rename, left, place)


def _put_right(ctx, path: str, own: str) -> None:
    """See to what runs left that were ended from outside, by a power cut say:
    put back what they had moved aside, and clear up."""
    left_over = [work for name in os.listdir(path)
                 if HALF_DONE.fullmatch(name)
                 and (work := os.path.join(path, name)) != own]
    now, back = _changed(own), []       # by the disk's clock, not this PC's
    for work in sorted(left_over, key=_changed, reverse=True):
        if not _has_ended(work, now):
            continue
        for left, place in list(_waiting(path, work)):
            if os.path.lexists(place):      # written again since
                continue
            try:
                _put_back(left, place)
            except OSError as exc:
                raise RuntimeError(
                    f"A run was cut off while it replaced {place}, and its "
                    f"old rows can't be put back: {exc.strerror or exc}. They "
                    f"are in {left}. If a file in it is open in another "
                    f"program, close it there. Then run this step again."
                ) from exc
            back.append(os.path.relpath(place, path))
        _remove(work)
    if back:
        ctx.log(f"put back first, after a run that was cut off: "
                f"{', '.join(back[:3])}"
                + (f" and {len(back) - 3} more" if len(back) > 3 else ""))


def _claim(work: str, ctx) -> Optional[IO]:
    """Says that the run this folder belongs to is going, until it is closed."""
    while True:
        free, file = turns.claim(os.path.join(work, _BUSY))
        if free is not False:       # another run looks whether it is
            return file
        ctx.check_cancelled()
        time.sleep(0.01)


def _done_with(path: str, work: str, busy: Optional[IO]) -> None:
    if busy is not None:
        busy.close()
    if not any(_waiting(path, work)):
        _remove(work)


def _has_ended(work: str, now: float) -> bool:
    """Whether the run that this folder belongs to is over. Where the disk
    knows no locks, it is taken to be after half a day without a change."""
    lock = os.path.join(work, _BUSY)
    free, file = turns.claim(lock) if os.path.exists(lock) else (None, None)
    if file is not None:
        file.close()
    return now - _changed(work) > 12 * 3600 if free is None else free


def _changed(work: str) -> float:
    latest = 0.0
    for folder in (work, os.path.join(work, _OLD)):
        try:
            latest = max(latest, os.path.getmtime(folder))
        except OSError:     # there is none, or its run clears up just now
            pass
    return latest


def _forget_the_list(path: str) -> None:
    """fastparquet's list of the files in a folder. The one that is there
    names files that are about to go, and hides those of other runs. Without
    one, the folder itself is looked through."""
    for name in ("_metadata", "_common_metadata"):
        if os.path.isfile(there := os.path.join(path, name)):
            _let_go(there)
            _patiently(os.remove, there)


def _drop_empty(path: str, rel: str) -> None:
    while rel:
        try:
            os.rmdir(os.path.join(path, rel))
        except OSError:
            return
        rel = os.path.dirname(rel)


def _remove(work: str) -> None:
    """As much of it as can go. The file that says whether its run is going
    goes last: by it the next run knows that it may clear up what is left."""
    with suppress(FileNotFoundError):
        for name in os.listdir(work):
            if name != _BUSY:
                _delete(os.path.join(work, name))
        if set(os.listdir(work)) <= {_BUSY}:
            _delete(work)


def _delete(there: str) -> None:
    if os.path.isdir(there):
        shutil.rmtree(there, ignore_errors=True)
        if not os.path.lexists(there):
            return
        for root, _, files in os.walk(there):
            for name in files:
                _let_go(os.path.join(root, name))
        shutil.rmtree(there, ignore_errors=True)
    else:
        _let_go(there)
        with suppress(OSError):
            os.remove(there)


def _let_go(file: str) -> None:
    """Windows keeps a file that is read-only."""
    with suppress(OSError):
        os.chmod(file, stat.S_IWRITE | stat.S_IREAD)


def _patiently(act, *args):
    """Windows moves no folder while another program, such as a virus
    scanner, reads a file in it. Most have finished in no time."""
    until = time.monotonic() + 3
    while True:
        try:
            return act(*args)
        except PermissionError:
            if time.monotonic() >= until:
                raise
            time.sleep(0.02)
