from __future__ import annotations

import ctypes
import logging
import os
import stat
import sys
from itertools import cycle
from threading import Event, RLock, Thread
from typing import Self, TextIO

_RESET = "\x1b[0m"
_DIM = "\x1b[90m"
_CYAN = "\x1b[36m"
_LEVEL_COLORS = {
    logging.DEBUG: _CYAN,
    logging.INFO: "\x1b[32m",
    logging.WARNING: "\x1b[33m",
    logging.ERROR: "\x1b[31m",
    logging.CRITICAL: "\x1b[1;31m",
}

_CONSOLE_LOCK = RLock()
_active_spinner: Spinner | None = None


def _supports_unicode(stream: TextIO) -> bool:
    encoding = (getattr(stream, "encoding", None) or "utf-8").lower()
    return "utf" in encoding or "65001" in encoding


def _is_tty(stream: TextIO) -> bool:
    if getattr(stream, "isatty", lambda: False)():
        return True
    if not (os.environ.get("MSYSTEM") and hasattr(stream, "fileno")):
        return False
    try:
        return not stat.S_ISREG(os.fstat(stream.fileno()).st_mode)
    except (OSError, ValueError):
        return False


def _enable_windows_vt() -> bool:
    if sys.platform != "win32":
        return True
    try:
        k32 = ctypes.windll.kernel32
        handle = k32.GetStdHandle(-12)
        mode = ctypes.c_uint32()
        return bool(
            handle not in (0, -1)
            and k32.GetConsoleMode(handle, ctypes.byref(mode))
            and (mode.value & 0x0004 or k32.SetConsoleMode(handle, mode.value | 0x0004))
        )
    except (AttributeError, OSError):
        return False


def _use_color(stream: TextIO) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR", "") not in ("", "0"):
        return True
    if os.environ.get("TERM") == "dumb" or not _is_tty(stream):
        return False
    return _enable_windows_vt() or bool(os.environ.get("WT_SESSION"))


class ColorFormatter(logging.Formatter):
    def __init__(self, *, use_color: bool = False, sep: str = "│") -> None:
        super().__init__(datefmt="%H:%M:%S")
        self.use_color = use_color
        self.sep = sep

    def format(self, record: logging.LogRecord) -> str:
        ts = f"{self.formatTime(record, self.datefmt)}.{int(record.msecs):03d}"
        level = f"{record.levelname:<8}"
        msg = record.getMessage()

        if self.use_color:
            color = _LEVEL_COLORS.get(record.levelno, "")
            line = (
                f"{_DIM}{ts} {self.sep}{_RESET} {color}{level}{_RESET} {self.sep} {msg}"
            )
        else:
            line = f"{ts} {self.sep} {level} {self.sep} {msg}"

        if record.exc_info:
            if not record.exc_text:
                record.exc_text = self.formatException(record.exc_info)
            line = f"{line}\n{record.exc_text}"
        return line


class Spinner:
    _UNICODE_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    _ASCII_FRAMES = "\\|/-"

    def __init__(
        self,
        message: str,
        *,
        stream: TextIO | None = None,
        interval: float = 0.08,
    ) -> None:
        self.message = message
        self.stream: TextIO = sys.stderr if stream is None else stream
        self.interval = interval
        self.enabled = _is_tty(self.stream)
        self._use_color = _use_color(self.stream)
        self._frames = (
            self._UNICODE_FRAMES
            if _supports_unicode(self.stream)
            else self._ASCII_FRAMES
        )
        self._stop = Event()
        self._thread: Thread | None = None
        self._width = 0

    def clear_unlocked(self) -> None:
        if self._width:
            self.stream.write(
                "\r\x1b[2K" if self._use_color else "\r" + " " * self._width + "\r"
            )
            self.stream.flush()
            self._width = 0

    def _draw(self, frame: str) -> None:
        plain = f"{frame} {self.message}"
        rendered = (
            f"{_CYAN}{frame}{_RESET} {self.message}" if self._use_color else plain
        )
        with _CONSOLE_LOCK:
            if self._stop.is_set():
                return
            if self._use_color:
                self.stream.write(f"\r\x1b[2K{rendered}")
            else:
                pad = " " * max(0, self._width - len(plain))
                self.stream.write(f"\r{rendered}{pad}")
            self.stream.flush()
            self._width = len(plain)

    def _spin(self) -> None:
        for frame in cycle(self._frames[1:] + self._frames[:1]):
            if self._stop.wait(self.interval):
                break
            self._draw(frame)

    def __enter__(self) -> Self:
        global _active_spinner
        if self.enabled:
            with _CONSOLE_LOCK:
                _active_spinner = self
                self._draw(self._frames[0])
            self._thread = Thread(name="spinner", target=self._spin, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        global _active_spinner
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        with _CONSOLE_LOCK:
            self.clear_unlocked()
            if _active_spinner is self:
                _active_spinner = None


class ConsoleHandler(logging.StreamHandler):
    def emit(self, record: logging.LogRecord) -> None:
        with _CONSOLE_LOCK:
            if _active_spinner is not None and _active_spinner.stream is self.stream:
                _active_spinner.clear_unlocked()
            super().emit(record)


def setup_logging(verbosity: int = 0, *, stream: TextIO | None = None) -> None:
    target = sys.stderr if stream is None else stream
    app_level, root_level = {
        0: (logging.WARNING, logging.WARNING),
        1: (logging.INFO, logging.WARNING),
        2: (logging.DEBUG, logging.WARNING),
    }.get(max(0, verbosity), (logging.DEBUG, logging.DEBUG))

    root = logging.getLogger()
    for existing in list(root.handlers):
        if isinstance(existing, ConsoleHandler):
            root.removeHandler(existing)
            existing.close()

    sep = "│" if _supports_unicode(target) else "|"

    handler = ConsoleHandler(target)
    handler.setFormatter(ColorFormatter(use_color=_use_color(target), sep=sep))

    root.setLevel(root_level)
    root.addHandler(handler)
    logging.getLogger("hltb").setLevel(app_level)
    for name in ("urllib3", "requests"):
        logging.getLogger(name).setLevel(logging.NOTSET)
