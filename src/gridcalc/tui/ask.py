"""The `:ask` panel: a conversation with the agent, at the right of the grid.

The grid is not thread-safe, so the terminal's thread holds the lock the agent
edits under, from the first `:ask` until it exits, and lets it go only while
it waits for a key in the main loop or in this panel (`Panel.wait`). The agent
therefore never edits during a command, a prompt or a redraw.
"""

from __future__ import annotations

import curses
import secrets
import textwrap
import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar

from ..ask import Entry, Session, choose, chosen
from ..commands import range_a1
from ..config import Config
from ..engine import Grid
from .render import CP_CHROME, CP_ERROR, CP_GUTTER, CP_SPILL, draw
from .undo import UndoManager

MIN_WIDTH = 34
MAX_WIDTH = 64
INPUT_ROWS = 5
_T = TypeVar("_T")


class _Host:
    """The open workbook, as `gridcalc.live` needs it."""

    def __init__(self, g: Grid, undo: UndoManager, lock: threading.RLock) -> None:
        self._g = g
        self._undo = undo
        self._lock = lock
        self._id = secrets.token_hex(4)

    def _touch(self) -> dict[str, Any]:
        self._g.dirty = 1
        return {}

    def _revision(self) -> str:
        return f"{self._id}-{self._g.changes}"


class Panel:
    """One per run of the app. Make it on the terminal's thread, which then owns the lock."""

    def __init__(self, g: Grid, undo: UndoManager, config: Config) -> None:
        self._g = g
        self._undo = undo
        self._base = config
        self._config = chosen(config)
        self._lock = threading.RLock()
        self._lock.acquire()
        self.open = False
        self.focused = False
        self.text = ""  # the message being typed
        self.message = ""  # shown until the next key
        self._up = 0  # lines scrolled back from the end
        self._started = 0.0
        self.session = self._session()

    def _session(self) -> Session:
        return Session(_Host(self._g, self._undo, self._lock), self._config)

    @property
    def running(self) -> bool:
        return self.session.running

    def new(self) -> None:
        """End the conversation and start an empty one."""
        self.session.close()
        self.session = self._session()
        self._up = 0

    def choose(self, provider: str, model: str | None) -> None:
        """Change the provider or model, in a new conversation unless they are the current ones."""
        try:
            config = choose(self._base, provider, model)
        except OSError as exc:
            self.message = f"cannot save the choice: {exc.strerror or exc}"
            return
        if config != self._config:
            self._config = config
            self.new()

    def close(self) -> None:
        """End the conversation as the app exits."""
        self._lock.release()
        self.session.close(wait=True)
        self._lock.acquire()

    def wait(self, read: Callable[[], _T]) -> _T:
        """``read()``, during which the agent may edit the workbook."""
        self._lock.release()
        try:
            return read()
        finally:
            self._lock.acquire()

    # --- keys -------------------------------------------------------------

    def focus(
        self,
        stdscr: curses.window,
        text: str = "",
        sel: tuple[int, int, int, int] | None = None,
    ) -> None:
        """Take keys until the user returns to the grid.

        ``text`` is sent at once only if the panel has been open before, so its
        line on where messages go is seen first.
        """
        seen = self.open or bool(self.session.entries)
        self.open = self.focused = True
        if text:
            self.text = text
            if seen:
                self._send(sel)
        try:
            while self.open:
                draw(stdscr, self._g, "ASK", "", sel=sel)
                stdscr.refresh()
                if self.ask_model(stdscr):
                    continue
                stdscr.timeout(100 if self.running else -1)
                ch = self.wait(stdscr.get_wch)
                stdscr.timeout(-1)
                if ch != -1 and not self._key(stdscr, ch, sel):
                    break
        finally:
            self.focused = False

    def _key(
        self, stdscr: curses.window, ch: int | str, sel: tuple[int, int, int, int] | None
    ) -> bool:
        """Handle a key. False returns to the grid."""
        self.message = ""
        if ch == "\x1b" or ch == 27:
            return False
        if ch in ("\x03", 3):
            if self.running:
                self.session.stop()
            else:
                self.open = False
        elif ch in ("\x0e", 14):  # Ctrl-N
            self.new()
        elif ch in ("\r", "\n", 10, 13, curses.KEY_ENTER):
            stdscr.timeout(0)
            after = stdscr.get_wch()
            if after == -1:
                self._send(sel)
            else:  # the line break of a pasted text
                self.text += " "
                return self._key(stdscr, after, sel)
        elif ch in ("\x7f", "\x08", 127, 8, curses.KEY_BACKSPACE):
            self.text = self.text[:-1]
        elif ch in ("\x15", 21):  # Ctrl-U
            self.text = ""
        elif ch in (curses.KEY_PPAGE, curses.KEY_UP):
            self._up += 10 if ch == curses.KEY_PPAGE else 1  # `draw` limits it
        elif ch in (curses.KEY_NPAGE, curses.KEY_DOWN):
            self._up = max(0, self._up - (10 if ch == curses.KEY_NPAGE else 1))
        elif isinstance(ch, int) and 32 <= ch < 127:
            self.text += chr(ch)
        elif isinstance(ch, str) and (ch.isprintable() or ch == "\t"):
            self.text += ch.expandtabs(1)
        return True

    def _send(self, sel: tuple[int, int, int, int] | None) -> None:
        c1, r1, c2, r2 = sel or (self._g.cc, self._g.cr, self._g.cc, self._g.cr)
        self.message = self.session.send(
            self.text, f"{self._g._active.name}!{range_a1(c1, r1, c2, r2)}"
        )
        if not self.message:
            self.text = ""
            self._up = 0
            self._started = time.monotonic()

    def ask_model(self, stdscr: curses.window) -> bool:
        """Show what the agent asks to do and take the answer. False if it asks nothing."""
        q = self.session.approval.question
        if q is None:
            return False
        top = 0
        while self.session.approval.question is q:
            body = [
                part
                for line in q["text"].splitlines()
                for part in _wrap(line, curses.COLS - 3, exact=True)
            ]
            note = _wrap(q["note"], curses.COLS - 1)
            room = max(1, curses.LINES - 4 - len(note))
            top = max(0, min(top, len(body) - room))
            stdscr.erase()
            stdscr.addnstr(0, 0, q["title"], curses.COLS - 1, curses.A_BOLD)
            for i, line in enumerate(note, start=1):
                stdscr.addnstr(i, 0, line, curses.COLS - 1)
            for i, line in enumerate(body[top : top + room], start=len(note) + 2):
                stdscr.addnstr(i, 0, f"  {line}", curses.COLS - 1)
            shown = f"lines {top + 1}-{min(top + room, len(body))}/{len(body)}"
            keys = f"  [y] allow  [n] refuse  [j/k] scroll  {shown}"
            stdscr.addnstr(curses.LINES - 1, 0, keys, curses.COLS - 1, curses.A_BOLD)
            stdscr.refresh()
            stdscr.timeout(250)  # the question ends if it is not answered in time
            ch = stdscr.getch()
            stdscr.timeout(-1)
            if ch in (ord("y"), ord("n"), 27, 3):
                self.session.approval.answer(q["id"], ch == ord("y"))
            elif ch in (ord("j"), curses.KEY_DOWN):
                top += 1
            elif ch in (ord("k"), curses.KEY_UP):
                top -= 1
            elif ch in (ord(" "), curses.KEY_NPAGE):
                top += room
            elif ch == curses.KEY_PPAGE:
                top -= room
        return True

    # --- drawing ----------------------------------------------------------

    def width(self) -> int:
        """Columns the panel takes; all of a narrow screen while it has the keys."""
        if not self.open:
            return 0
        if curses.COLS < 2 * MIN_WIDTH:
            return curses.COLS if self.focused else 0
        return max(MIN_WIDTH, min(MAX_WIDTH, curses.COLS * 2 // 5))

    def draw(self, stdscr: curses.window) -> None:
        w = self.width()
        if not w:
            return
        x = curses.COLS - w
        inner = w - 3
        dim = curses.A_DIM
        s = self.session

        def put(y: int, text: str, attr: int = 0) -> None:
            if 0 <= y < curses.LINES:
                stdscr.addnstr(y, x, f"| {text:<{inner}}", w - 1, attr)

        state = f"working {time.monotonic() - self._started:.0f}s" if self.running else ""
        if not state and s.usage.cost:
            state = f"${s.usage.cost:.3f}"
        name = f"Ask  {s.model.rpartition('/')[2]}"[: max(0, inner - len(state) - 1)]
        put(0, name + state.rjust(inner - len(name)), curses.color_pair(CP_CHROME) | curses.A_BOLD)

        typed = _wrap(self.text + ("_" if self.focused else ""), inner - 2, exact=True)[
            -INPUT_ROWS:
        ]
        notice = _wrap(s.notice, inner)
        if not self.focused:
            keys = ":ask to type here"
        elif self.running:
            keys = "^C stop  Esc grid"
        else:
            keys = "Enter send  Esc grid  ^N new  ^C close"
        foot = [("-" * inner, dim)]
        foot += [((">" if i == 0 else " ") + f" {t}", 0) for i, t in enumerate(typed)]
        if self.message:
            foot += [(t, curses.color_pair(CP_ERROR)) for t in _wrap(self.message, inner)]
        foot += [(t, dim) for t in [*notice, keys]]

        room = max(0, curses.LINES - 1 - len(foot))
        lines = [line for e in s.entries for line in _lines(e, inner)]
        if not lines:
            lines = [(t, dim) for t in _wrap("Ask for a sheet, a change or a model.", inner)]
        self._up = max(0, min(self._up, len(lines) - room))
        end = len(lines) - self._up
        view = lines[max(0, end - room) : end]
        view += [("", 0)] * (room - len(view))
        for y, (text, attr) in enumerate(view + foot, start=1):
            put(y, text, attr)


def _lines(e: Entry, width: int) -> list[tuple[str, int]]:
    """An entry as screen lines and their attributes, with a blank line after a message."""
    if e.kind == "user":
        return [(t, curses.A_BOLD) for t in _wrap(f"> {e.text}", width)] + [("", 0)]
    if e.kind == "text":
        lines = [t for line in e.text.strip().splitlines() for t in _wrap(line, width)]
        return [(t, 0) for t in lines] + [("", 0)] if lines else []
    if e.failed:
        text = f"{e.text}: {e.detail}" if e.detail else e.text
        attr = curses.color_pair(CP_ERROR if e.kind == "note" else CP_GUTTER)
        return [(t, attr) for t in _wrap(f"- {text}", width)[:4]]
    return [(t, curses.color_pair(CP_SPILL)) for t in _wrap(f"- {e.text}", width)[:2]]


def _wrap(text: str, width: int, exact: bool = False) -> list[str]:
    """``text`` in lines of ``width``; control characters show as ``?``.

    ``exact`` keeps the spaces at a line break.
    """
    text = "".join(c if c.isprintable() else "?" for c in text.expandtabs(4))
    return textwrap.wrap(
        text, max(1, width), drop_whitespace=not exact, replace_whitespace=False
    ) or [""]
