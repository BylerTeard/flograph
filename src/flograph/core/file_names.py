"""File names made of values: a customer, a page's title, a month.

A name may hold less than a value does. `Fjord A/S.pdf` is a file S.pdf in a
folder "Fjord A", and on Windows `Beta: West.pdf` is an empty file Beta, whose
report is kept where nobody finds it, without an error. What the system can't
hold becomes a dash, and what it can stays: on Linux and a Mac there may well
be a `Beta: West.csv` from before.

One rule for the steps that write a file and for those that read one, or the
second wouldn't find what the first has written. `system` is what `sys.platform`
says, but "win10" for a Windows before 11.
"""
from __future__ import annotations

import os
import re
import sys
import unicodedata

_WINDOWS_10 = "win10"
WINDOWS = ("win32", _WINDOWS_10)
#: The one this runs on
SYSTEM = (_WINDOWS_10 if sys.platform == "win32"
          and sys.getwindowsversion().build < 22000 else sys.platform)

_NOT_ON_WINDOWS = re.compile(r'[:*?"<>|\x00-\x1f]')
#: The same without what stands for any text in a pattern such as `2026-*`
_NOT_IN_A_PATTERN = re.compile(r'[:"<>|\x00-\x1f]')
_SLASH = re.compile(r"[\\/]")
#: C:, C:/reports, //server/reports or /home/anna: a path that says where it
#: begins
_FULL = re.compile(r"[A-Za-z]:(?:[\\/]|$)|[\\/]")
#: https://example.org/a?b=c, simplecache::s3://bucket/key, or a picture as
#: text
_ADDRESS = re.compile(
    r"\s*(?:(?:\w+::)*[a-z][a-z0-9+.-]+://|data:[^\s,;]*[,;])", re.IGNORECASE)

#: Stands for the { of a cell of a table in the name of a report. Save Report
#: fills in the {date} that somebody typed there, and not one in the data. No
#: text has this character: Unicode sets it aside.
BRACE = "\ufdd2"

#: Ends the name of a report that ends in a value, for the same step: what
#: follows the point in `St.Mary` is no ending.
VALUE_ENDS = "\ufdd3"

#: Windows takes these off a name, and then looks for the file with them
_AT_THE_END = re.compile(r"(?<=[^\\/ .])[ .]+(?=[\\/]|$)")

#: Windows counts characters, the others bytes
_LONGEST = 255

#: Windows takes these for a device. Before Windows 11 also with an ending: a
#: report saved as `con.pdf` or `NUL.html` is not there afterwards.
_DEVICE = r"(?<![^\\/])(con|prn|aux|nul|(?:com|lpt)[1-9¹²³])(?=%s[\\/]|$)"
_DEVICES = {"win32": re.compile(_DEVICE % "", re.IGNORECASE),
            _WINDOWS_10: re.compile(_DEVICE % r"\.|", re.IGNORECASE)}


def from_value(value, slashes: bool = False, system: str = SYSTEM,
               pattern: bool = False) -> str:
    """A value as part of a path, a dash for each character that a name can't
    hold. With `slashes` for those too, on every system: where a value is a
    name and never a path. Not for a * or a ? where it may be a `pattern`."""
    text = str(value).replace("\0", "-")
    if system in WINDOWS:
        text = (_NOT_IN_A_PATTERN if pattern else _NOT_ON_WINDOWS).sub(
            "-", text)
    if slashes:
        text = _SLASH.sub("-", text)
        if text.strip(" ") and not text.strip(" ."):
            text = text.replace(".", "-")       # `..` is the folder above
    return text


def is_full(path: str) -> bool:
    """Whether this is a path from a drive, a server or the root down."""
    return _FULL.match(path) is not None


def is_address(path: str) -> bool:
    """Whether this is no file, but something to be asked for elsewhere."""
    return _ADDRESS.match(path) is not None


def whole(name: str, system: str = SYSTEM) -> str:
    """A name, or a few with slashes between, that values went into: on
    Windows none ends in a point or a space, and none is a device."""
    if system not in WINDOWS:
        return name
    return _DEVICES[system].sub(r"\1_", _AT_THE_END.sub("", name))


def too_long(name: str, system: str = SYSTEM) -> str:
    """Why no disk has room for this name of a file or folder, or for one of a
    few with slashes between. "" if there is room."""
    for part in _SLASH.split(name):
        if _LONGEST < len(part if system in WINDOWS else
                          part.encode(errors="replace")):
            return (f"the name {part[:40]}… is too long for a file: it has "
                    f"{len(part)} characters. Use a shorter value in it")
    return ""


def key(path: str, system: str = SYSTEM) -> str:
    """The same for each name of one file. On Windows, and on the disk that a
    Mac usually has, `ACME.pdf` is `Acme.pdf`. For a Mac an é is also the same
    as an e with an accent after it."""
    path = os.path.abspath(path)
    if system == "darwin":
        path = unicodedata.normalize("NFC", path)
    return path.lower() if system in (*WINDOWS, "darwin") else path
