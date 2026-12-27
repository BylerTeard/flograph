"""Saving a report page from inside a run — the Save Report node's way to
the window.

A report is rendered by the window, not by a node: it needs the whole graph
(embeds are found by label), the output cache, a QTextDocument, and for web
charts Chromium printing to PDF — all GUI-thread things a node's `ctx`
deliberately does not reach. So the node asks here, and a window that has
registered an exporter does the render on its own thread and hands back the
path and the HTML while the node's worker waits.

Ordering is not this module's problem: the node depends on everything its
page embeds through derived report edges (core.reportlinks), so by the time
it runs they are all in the cache.

Qt-free on purpose. `flograph run` registers an exporter as the window does.
With none registered the node fails saying so instead of hanging. A page's
Markdown needs no drawing, and is saved from here (`save_markdown`).

The file-name half (`{page}`/`{date}`/`{time}` and what to do when the file
exists) is pure. The window calls `prepare_path` before it renders — it is
the side that knows the page's title — so a "Fail" never pays for a render.

Whoever draws only hands over what is to be in the file. The node's worker
writes it (`put_in_place`), beside the old report until it is finished: a
network folder can be slow, and a report that is open in another program is
waited for.
"""
from __future__ import annotations

import contextlib
import errno
import ntpath
import os
import re
import shutil
import threading
import uuid
import weakref
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from flograph.core import clock, file_names
from flograph.core.container import (
    SWAP_PATIENCE_S, FileInUse, clear_leftovers, flush_to_disk, replace_file,
)
from flograph.unattended import take_note_away

#: "Markdown" is the page as written — Save Report Markdown's format, not
#: one Save Report offers.
FORMATS = {"HTML": ".html", "PDF": ".pdf", "Markdown": ".md"}

#: What somebody typed at the end of a name and meant for an ending: the file
#: is read under it. `Sales 2026.09` and `St. Mary` have none.
_TYPED_ENDING = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,9}$")

#: The endings that a value or a title may bring along. After any other the
#: format's own is added.
ENDINGS = {
    "HTML": (".html", ".htm", ".xhtml", ".aspx"),
    "PDF": (".pdf",),
    "Markdown": (".md", ".markdown", ".mdown", ".mkd", ".mdx", ".qmd", ".rmd",
                 ".txt", ".text", ".rst", ".adoc", ".org", ".tex"),
}
IF_EXISTS = ("Overwrite", "Add a number", "Fail")

TOKENS = {
    "page": "the report page's title",
    "date": "today, as 2026-09-24",
    "time": "the time, as 14-05-09",
    "datetime": "both, as 2026-09-24 14-05-09",
}
_TOKEN_RE = re.compile(r"\{([A-Za-z_]*)\}")

#: How often a waiting worker looks up to see whether Stop was pressed.
_POLL_SECONDS = 0.1


class ReportExportError(Exception):
    """The report could not be saved. The message is for the user."""


def refusal(problems: list) -> str:
    """Why a report with problems in it was not saved, for the node."""
    unique = list(dict.fromkeys(problems))
    more = f" (+{len(unique) - 1} more)" if len(unique) > 1 else ""
    return (f"not saved — the report has errors: {unique[0]}{more}. Set "
            f"'If the report has errors' to Save anyway to save it with "
            f"the gaps marked")


# ------------------------------------------------------------- file names

def safe_name(text: str) -> str:
    """A page's title as a name. It has always been one for every system."""
    text = str(text or "").strip(" .")
    return file_names.from_value(text, slashes=True, system="win32").strip(
        " .") or "Report"


def _with_ending(path: str, fmt: str, typed: bool, system: str) -> str:
    """The path with the format's ending, unless it has one, and a name that
    the system takes for a file. `typed`: the name ends as somebody typed it,
    and not in a value."""
    windows = system in file_names.WINDOWS
    name = re.split(r"[\\/]" if windows else "/", path)[-1]
    folder = path[:len(path) - len(name)]
    if typed:
        found = _TYPED_ENDING.search(name)
        ending = found[0] if found else ""
    else:
        ending = next((known for known in ENDINGS.get(fmt, ENDINGS["HTML"])
                       if name.lower().endswith(known)), "")
    stem = name[:len(name) - len(ending)]
    if not stem.strip(" ."):
        raise ReportExportError(
            f"Save to has a folder and no file name: {path}")
    if windows:
        # A colon after the drive opens a hidden part of a file.
        drive = "" if folder else ntpath.splitdrive(stem)[0]
        stem = drive + file_names.from_value(stem[len(drive):], system=system)
    if not ending:
        stem, ending = stem.rstrip(" ."), FORMATS.get(fmt, ".html")
    name = file_names.whole(stem + ending, system)
    why = file_names.too_long(name, system)
    if why:
        raise ReportExportError(why)
    return folder + name


def expand_name(template: str, page_title: str,
                now: Optional[datetime] = None) -> str:
    """The path with every `{token}` filled in. An unknown token raises,
    rather than leaving `{dte}` in a file name to be found next month."""
    now = now or datetime.now()
    values = {
        "page": safe_name(page_title),
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H-%M-%S"),
        "datetime": now.strftime("%Y-%m-%d %H-%M-%S"),
    }

    def fill(match: re.Match) -> str:
        name = match.group(1).lower()
        if name not in values:
            known = ", ".join("{" + t + "}" for t in TOKENS)
            raise ReportExportError(
                f"{match.group(0)} is not something a file name can hold "
                f"— use {known}")
        return values[name]

    return _TOKEN_RE.sub(fill, str(template or "")).replace(
        file_names.BRACE, "{").replace(file_names.VALUE_ENDS, "")


def target_path(template: str, fmt: str, page_title: str, if_exists: str,
                now: Optional[datetime] = None,
                taken: Callable[[str], bool] = os.path.exists,
                system: str = file_names.SYSTEM) -> str:
    """Where this save writes: tokens filled, the format's ending added
    when the name has none, and the if-exists rule applied."""
    typed = not str(template or "").rstrip().endswith(
        ("}", file_names.VALUE_ENDS))
    path = expand_name(template, page_title, now).strip()
    if not path:
        raise ReportExportError(
            "no file set — choose where to save in the node's properties")
    path = _with_ending(os.path.expanduser(path), fmt, typed, system)
    if if_exists == "Overwrite" or not taken(path):
        return path
    if if_exists == "Fail":
        raise ReportExportError(
            f"{path} already exists — set 'If the file exists' to Overwrite "
            f"or Add a number, or put {{date}} or {{time}} in the name")
    root, ext = os.path.splitext(path)
    number = 2
    while taken(f"{root} ({number}){ext}"):
        number += 1
    return f"{root} ({number}){ext}"


# ---------------------------------------------------------- the hand-off

@dataclass(eq=False)
class ExportRequest:
    """One save, as the worker asks for it. The window calls
    `prepare_path`, renders, fills `content`/`html`/`problems` (or `error`)
    and what else there is to say, and calls `done()`. The worker writes the
    file."""
    node_id: str
    page_id: str
    fmt: str
    template: str             # "Save to" as typed, tokens and all
    if_exists: str
    create_dirs: bool
    want_html: bool
    save_anyway: bool = False  # write it even with problems in it
    now: datetime = field(default_factory=clock.run_began)
    path: str = ""            # set by prepare_path; "" = write nothing
    content: bytes = b""      # the finished file
    html: str = ""
    markdown: str = ""        # the page's text, for a Markdown save
    problems: list = field(default_factory=list)
    advice: list = field(default_factory=list)      # see ui RenderedReport
    unreadable: list = field(default_factory=list)
    error: Optional[str] = None
    dated: bool = False       # the window found today's date on the page
    abandoned: bool = False   # the worker is gone, because of Stop mostly
    _done: threading.Event = field(default_factory=threading.Event,
                                   repr=False)

    def done(self) -> None:
        self._done.set()


#: The saves that have a name and no file yet. Two branches of a flow may ask
#: at the same moment, and "Add a number" would give both the same one.
_unwritten: set[ExportRequest] = set()
_names = threading.Lock()


def _taken(path: str) -> bool:
    return os.path.exists(path) or any(
        file_names.key(other.path) == file_names.key(path)
        for other in _unwritten)


def prepare_path(request: ExportRequest, page_title: str) -> None:
    """Settle where the request writes, making folders if asked. An empty
    "Save to" is allowed only when the HTML is wanted on the output — then
    nothing is written. Raises ReportExportError."""
    if not str(request.template or "").strip() and request.want_html:
        request.path = ""
        return
    with _names:
        request.path = target_path(request.template, request.fmt, page_title,
                                   request.if_exists, request.now, _taken)
        if not request.abandoned:
            _unwritten.add(request)
    if request.create_dirs:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(request.path)),
                        exist_ok=True)
        except OSError as exc:
            raise ReportExportError(str(exc)) from None


#: The file a report is written to beside the old one
_PART_RE = re.compile(r"\.~[0-9a-f]{10}\.tmp")

_WRITTEN_OVER = ("No new file may be made in this folder, so the report was "
                 "written straight into the old one. That could not be kept "
                 "safe meanwhile")


def put_in_place(path: str, content: bytes,
                 patience: float = SWAP_PATIENCE_S,
                 stopped: Callable[[], None] = lambda: None) -> str:
    """Write a finished report beside the old one, then swap it in: the old
    one is whole until the new one is. `patience`: how long to wait for a
    program that has the old one open, short on the window's thread. `stopped`
    raises if Stop was pressed. What comes back is for the user to know, or "".

    An OSError from here names the report and not the file beside it, so
    `engine.errors` can put it in words."""
    said = ""
    # through a link, which goes on pointing where it did
    target = os.path.realpath(path) if os.path.islink(path) else path
    # by a name of its own: the report's may be as long as a name can be
    part = os.path.join(os.path.dirname(target),
                        f".~{uuid.uuid4().hex[:10]}.tmp")
    try:
        there = os.path.exists(target)
        if there and not os.access(target, os.W_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        try:
            with open(part, "xb") as file:
                file.write(content)
            flush_to_disk(part)
            if there:
                shutil.copymode(target, part)
            stopped()
            replace_file(part, target, patience)
        except FileInUse:
            raise
        except PermissionError:     # it is the folder that is not to change
            if not there:
                raise
            stopped()
            with open(target, "r+b") as file:
                file.write(content)
                file.truncate()
            said = _WRITTEN_OVER
    except OSError as exc:
        raise OSError(exc.errno, exc.strerror, path) from exc
    finally:
        with contextlib.suppress(OSError):
            os.unlink(part)
    take_note_away(path)        # one that says it could not be made again
    return said


# ---------------------------------------------------------- without a window

def report_page(graph, request: ExportRequest):
    """The page a request is about. Raises ReportExportError without one."""
    page = graph.pages.get(request.page_id)
    if page is None or page.kind != "report":
        raise ReportExportError("choose the report page to save")
    return page


def save_markdown(request: ExportRequest, graph) -> None:
    """Fill in a Markdown request. It is the page as written: there is
    nothing to draw, so nothing can be missing from it."""
    page = report_page(graph, request)
    prepare_path(request, page.title)
    request.markdown = page.body
    request.content = page.body.encode("utf-8")


def markdown_exporter(graph) -> Callable[[ExportRequest], bool]:
    """An exporter for Markdown alone, to `register` where nothing can draw:
    a run that saves no other report needs no graphics libraries."""
    def offer(request: ExportRequest) -> bool:
        if request.fmt != "Markdown" or request.node_id not in graph.nodes:
            return False
        try:
            save_markdown(request, graph)
        except (ReportExportError, OSError) as exc:
            request.error = str(exc)
        request.done()
        return True
    return offer


# ------------------------------------------------------------- the asking

#: Each takes a request and returns True if it will serve it — it must then
#: call `request.done()`, from whatever thread, when it has. A window only
#: serves the nodes of its own graph, which is what keeps two windows (and
#: a test that builds several) from saving each other's reports. Held
#: weakly when it is a bound method, so a window nobody closed properly does
#: not live on in here.
_exporters: list = []
_lock = threading.Lock()


def _ref(exporter):
    if hasattr(exporter, "__self__"):
        return weakref.WeakMethod(exporter)
    return lambda: exporter


def _live() -> list[Callable[[ExportRequest], bool]]:
    with _lock:
        _exporters[:] = [ref for ref in _exporters if ref() is not None]
        return [ref() for ref in _exporters]


def register(exporter: Callable[[ExportRequest], bool]) -> None:
    with _lock:
        _exporters.append(_ref(exporter))


def unregister(exporter: Callable[[ExportRequest], bool]) -> None:
    with _lock:
        _exporters[:] = [ref for ref in _exporters
                         if ref() is not None and ref() != exporter]


def export(ctx, page_id: str, fmt: str, template: str, if_exists: str,
           create_dirs: bool, want_html: bool,
           save_anyway: bool = False) -> ExportRequest:
    """Ask a window to render and save, and wait for it. Called on the
    node's worker thread; Stop still works while it waits."""
    request = ExportRequest(node_id=ctx.node_id, page_id=page_id, fmt=fmt,
                            template=str(template or ""),
                            if_exists=if_exists, create_dirs=create_dirs,
                            want_html=want_html, save_anyway=save_anyway)
    try:
        if not any(exporter(request) for exporter in _live()):
            raise ReportExportError(
                "nothing here can draw a report. Run the flow in the flograph "
                "window or with `flograph run`. Save Report Markdown needs no "
                "drawing")
        while not request._done.wait(_POLL_SECONDS):
            ctx.check_cancelled()
        if request.error:
            raise ReportExportError(request.error)
        if request.path:
            said = put_in_place(request.path, request.content,
                                stopped=ctx.check_cancelled)
            if said:
                ctx.log(said)
            clear_leftovers(Path(os.path.realpath(request.path)), _PART_RE)
    finally:
        with _names:
            # by now it is written, or nobody wants it any more
            request.abandoned = True
            _unwritten.discard(request)
    # One file a day is what `{date}` in a name is for. Not `{time}`: that
    # would save another on every Run.
    if request.dated or re.search(r"\{date(?:time)?\}", request.template,
                                  re.IGNORECASE):
        clock.note_day()
    return request
