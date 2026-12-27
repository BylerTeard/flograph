"""What Windows shows of a run that nobody watches: a notification that opens
the log when it is clicked.

Here too is what is left to do when flograph itself comes to grief over a
schedule, as when an update is half done (`could_not_start`). For that this
needs nothing but Python's own modules: any other may be the one that is gone.

With FLOGRAPH_SCHEDULER=off in the environment nothing reaches Windows.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import traceback
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Optional
from xml.sax.saxutils import escape

#: What Windows knows the sender by. Not the window's own (`app.py`): what is
#: written down for that one changes the button on the taskbar.
_SENDER = "flograph.schedule"
_SENDER_KEY = rf"Software\Classes\AppUserModelId\{_SENDER}"

_SHOW = """\
$ErrorActionPreference = 'Stop'
[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('{xml}')
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{sender}').Show($toast)
"""


def _why_not() -> str:
    """Why nothing in Windows may be touched, or ""."""
    if os.environ.get("FLOGRAPH_SCHEDULER", "").strip().lower() == "off":
        return "FLOGRAPH_SCHEDULER is set to off."
    return "" if sys.platform == "win32" else "This is not Windows."


def register_name(icon: str = "") -> bool:
    """Have Windows know who the notifications are from: one entry in the
    registry, for this user, without which it shows none. To be called when the
    first schedule is made. `icon` is a picture that stays where it is."""
    if _why_not():
        return False
    import winreg
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _SENDER_KEY) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "flograph")
            if icon:
                winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, icon)
    except OSError:
        return False
    return True


def forget_name() -> bool:
    """Take that entry out again: the last schedule is gone."""
    if _why_not():
        return False
    import winreg
    with suppress(FileNotFoundError):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, _SENDER_KEY)
        except FileNotFoundError:
            raise
        except OSError:
            return False
    return True


def _has_name() -> bool:
    import winreg
    try:
        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CURRENT_USER, _SENDER_KEY))
    except OSError:
        return False
    return True


def notification(title: str, text: str, log: Optional[Path] = None) -> str:
    """What Windows' own PowerShell is given to show it. Plain letters only,
    whatever is in the names: it reads them in the PC's old code page."""
    def written(words: str) -> str:
        words = re.sub(r"[\x00-\x1f\ufffe\uffff]", " ", words)
        return escape(words, {"'": "&apos;", '"': "&quot;"}).encode(
            "ascii", "xmlcharrefreplace").decode()

    # a program that Microsoft's Store installed is shown its files where they
    # are not; Notepad has to be given the place they really are
    opens = (f' activationType="protocol" launch="'
             f'{written(Path(os.path.realpath(log)).as_uri())}"'
             if log else "")
    xml = (f'<toast{opens}><visual><binding template="ToastGeneric">'
           f'<text>{written(title)}</text><text>{written(text)}</text>'
           f'</binding></visual></toast>')
    return _SHOW.format(xml=xml, sender=_SENDER)


def tell(title: str, text: str, log: Optional[Path] = None) -> str:
    """Have Windows show a notification that opens the log when it is clicked.
    "" if it did, or why it didn't: that is never worth more than a line."""
    if why := _why_not():
        return why
    if not _has_name():
        return "this PC isn't set up for flograph's notifications."
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / (
        r"System32\WindowsPowerShell\v1.0\powershell.exe")
    try:
        done = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", "-"],
            input=notification(title, text, log).encode("ascii"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
            creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    return done.stdout.decode("ascii", "replace").strip()


def could_not_start(schedule_file: str) -> int:
    """`run --schedule` has raised what nobody expected, and there may be no
    record of a run to say so in. Windows starts it where Python has nowhere to
    print to, so its account of it goes into a file beside the records, and
    somebody is told. The exit code of a run that failed."""
    said = traceback.format_exc()
    with suppress(Exception):       # it may be what can't be imported
        from flograph import secrets
        said = secrets.hide(said)
    print(said, file=sys.stderr, flush=True)
    schedule = Path(schedule_file).absolute()
    name = "A scheduled flow"
    with suppress(Exception):
        flow = json.loads(schedule.read_text(encoding="utf-8"))["flow"]
        name = re.split(r"[\\/]", flow)[-1].rpartition(".")[0] or name
    log: Optional[Path] = schedule.parent.parent / "runs" / "last-start.txt"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            f"{datetime.now():%Y-%m-%d %H:%M:%S}\n{name} was not made: flograph "
            f"itself could not start, or stopped.\nIf flograph was being "
            f"updated then, the next run may work again. If not, install it "
            f"again.\n\nPython says:\n\n{said}", encoding="utf-8",
            errors="replace")
    except OSError:
        log = None
    tell(f"{name} was not made", "flograph itself could not start, or stopped."
         + (" Click to see why." if log else ""), log)
    return 1
