"""Drawing reports without a window, as `flograph run` does.

A report is laid out by Qt's text and, for a web chart, drawn by Chromium. Both
want an application that could open windows, though none is ever shown. It is
made once and stays until the process ends: neither Chromium nor what the
renderers keep between two reports outlives one.
"""
from __future__ import annotations

import os
import sys

from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtWidgets import QApplication


def application() -> "QApplication | None":
    """The application to draw with, or None if the program this runs in
    already has one that can't draw."""
    app = QCoreApplication.instance()
    if app is not None:
        return app if isinstance(app, QApplication) else None
    if sys.platform.startswith("linux") and not any(
            os.environ.get(name) for name in
            ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM")):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    # both before the application, as in app.main
    from flograph.ui.webprofile import claim_chromium_dirs
    QApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    claim_chromium_dirs()
    app = QApplication(sys.argv[:1])
    app.setApplicationName("flograph")
    app.setOrganizationName("flograph")
    # a web picture that is done with is the last window there is
    app.setQuitOnLastWindowClosed(False)
    return app


def delete_web_views() -> None:
    """Delete every web view while the application is still whole: see
    `app._tear_down`."""
    import shiboken6
    try:
        from PySide6.QtWebEngineWidgets import QWebEngineView
    except ImportError:
        return
    for view in [w for w in QApplication.allWidgets()
                 if isinstance(w, QWebEngineView)]:
        # deleting one can take another with it (a parent view's page)
        if shiboken6.isValid(view):
            release_gl_context()
            shiboken6.delete(view)


def release_gl_context() -> None:
    """Leave no GL context current (see `app._tear_down`)."""
    from PySide6.QtGui import QOpenGLContext

    context = QOpenGLContext.currentContext()
    if context is not None:
        context.doneCurrent()
