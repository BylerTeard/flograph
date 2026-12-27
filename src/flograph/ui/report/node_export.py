"""The window's half of the Save Report node (see engine.report_export).

A worker asks; this renders on the GUI thread and answers. The render is the
same one the page's Save HTML… and Export PDF… buttons do — `render_report`
at print resolution, then `report_html` or `pdf_bytes` — so the file a run
writes is the file a click would have. The worker writes it.

It needs nothing of the window but the thread: `flograph run` makes one of
these for its engine as well.

Requests are served one at a time. `render_report` re-enters the event loop
(a web chart is printed to a picture, and that waits), so a second request
arriving mid-render would otherwise start a render inside the first one. For
the same reason one waits until the window has drawn what it is drawing.
"""
from __future__ import annotations

from collections import deque

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QFontDatabase

from flograph.core import app_facts
from flograph.core.page_setup import shows_date
from flograph.core.reportlinks import card_text, embedded_nodes
from flograph.engine import report_export
from flograph.engine.report_export import ExportRequest, ReportExportError


#: How long until it is looked at again whether the window is done drawing.
LOOK_AGAIN_MS = 50


def _window_is_drawing() -> bool:
    """Whether this was called from inside a render of the window's: a page or
    a card on screen, which waits for a picture in an event loop. A report
    drawn there gets no pictures, or a grey box where one would be."""
    from . import html_snapshot, plotly_snapshot
    return (plotly_snapshot._batch is not None
            or plotly_snapshot._SNAPSHOTTER._busy
            or html_snapshot._SNAPSHOTTER._busy)


class ReportNodeExporter(QObject):
    # Emitted on the worker thread; this object lives on the GUI thread, so
    # the connection to a bound method below is queued onto it.
    asked = Signal(object)

    def __init__(self, engine, parent=None) -> None:
        super().__init__(parent)
        self._engine = engine
        self._queue: deque = deque()
        self._busy = False
        self.asked.connect(self._on_asked)
        report_export.register(self.offer)

    def close(self) -> None:
        report_export.unregister(self.offer)
        # anything still waiting would otherwise wait for a window that is
        # going away — until Stop, which a closing app may never press
        while self._queue:
            request = self._queue.popleft()
            request.error = "the window closed before the report was saved"
            request.done()

    # ------------------------------------------------ worker thread

    def offer(self, request: ExportRequest) -> bool:
        """Serve this request if the node is in this window's graph."""
        try:
            if request.node_id not in self._engine.graph.nodes:
                return False
            self.asked.emit(request)
        except RuntimeError:      # the window's C++ side is already gone
            return False
        return True

    # --------------------------------------------------- GUI thread

    def _on_asked(self, request: ExportRequest) -> None:
        self._queue.append(request)
        self._serve_all()

    def _serve_all(self) -> None:
        if self._busy or not self._queue:
            return
        if _window_is_drawing():
            QTimer.singleShot(LOOK_AGAIN_MS, self._serve_all)
            return
        self._busy = True
        try:
            while self._queue:
                self._serve(self._queue.popleft())
        finally:
            self._busy = False

    def _serve(self, request: ExportRequest) -> None:
        try:
            if not request.abandoned:
                self._save(request)
        except ReportExportError as exc:
            request.error = str(exc)
        except OSError as exc:
            request.error = f"could not write {request.path}: {exc}"
        except Exception as exc:  # noqa: BLE001 — the node reports it
            request.error = f"{type(exc).__name__}: {exc}"
        finally:
            request.done()

    def _save(self, request: ExportRequest) -> None:
        graph = self._engine.graph
        if request.fmt == "Markdown":
            report_export.save_markdown(request, graph)
            return
        from .export import pdf_bytes
        from .html import report_html
        from .render import render_report

        page = report_export.report_page(graph, request)
        report_export.prepare_path(request, page.title)
        if not QFontDatabase.families():
            # every letter would be a black box, without a word about it
            raise ReportExportError(
                "there are no fonts here to write a report with. Install "
                "some, such as DejaVu")
        # a Report card on the page is set there as its text
        texts = [page.body, *(card_text(graph.nodes[node_id]) or ""
                              for node_id in embedded_nodes(graph, page.body))]
        request.dated = (
            any("[[flograph.date" in text.casefold() for text in texts)
            or shows_date(page.setup))

        def drawn(live: bool):
            with app_facts.given(graph, app_facts.of_run_so_far(self._engine)):
                rendered = render_report(page.body, graph, self._engine.cache,
                                         image_scale=2.0, setup=page.setup,
                                         page_break_rule=False, live=live)
            request.problems += [*rendered.out_of_date, *rendered.problems]
            return rendered

        # a web page and paper are each set in their own way
        if request.fmt == "HTML" or request.want_html:
            rendered = drawn(live=True)
            if request.abandoned:
                return
            html = report_html(rendered, page.title, setup=page.setup,
                               custom_css=page.custom_css, web=page.web)
            request.content = html.encode("utf-8")
            request.html = html if request.want_html else ""
        if request.fmt == "PDF" and request.path:
            rendered = drawn(live=False)
            if request.abandoned:
                return
            request.advice = rendered.advice
            request.unreadable = rendered.unreadable
            request.content = pdf_bytes(rendered.document, title=page.title,
                                        setup=page.setup,
                                        problems=request.problems)
        if request.problems and not request.save_anyway:
            raise ReportExportError(report_export.refusal(request.problems))
