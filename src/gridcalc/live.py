"""The MCP tools on the workbook open in the desktop app (`docs/dev/live-workbook.md`).

`LiveWorkspace` runs the tools inside the app. Reads, what-if runs and models
use a copy, so the app's lock is held only to serialise the workbook. Edits
change the open workbook under the lock, each as one undo step, and nothing
here saves.

`Share` listens on a Unix socket in a directory only the user can open.
`Relay` is the other end, in `gridcalc-mcp --app`. Messages are JSON over
``send_bytes``; ``send`` and ``recv`` unpickle, which would run a peer's code.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import fields, is_dataclass, replace
from multiprocessing.connection import Client, Connection, Listener
from pathlib import Path
from typing import Any, Protocol

from .book import Book
from .engine import Grid, Mode
from .formula import parse
from .formula.ast_nodes import PyCall
from .formula.errors import FormulaError
from .loader import load_workbook, save_workbook
from .mcptools import (
    _SNAPSHOTS,
    MAX_LISTED,
    STYLE,
    Snapshot,
    Tool,
    ToolError,
    Workspace,
    _at,
    _cell_errors,
    _is_error,
    _snapshot,
)
from .sandbox import MODULE_ALIASES, LoadPolicy, _parse_requirement
from .undo import UndoEntry, UndoManager

ANSWER_S = 120.0  # how long a model waits for the user to allow it

ACCESS = ("off", "read", "edit")
_OPEN = Path("@open")
_FILE_ONLY = ("create_workbook", "check_workbook")
_FILE_ARGS = ("path", "save_as", "allow_loss")
_DIRECT = ("describe_workbook", "read_cells", "explain_cell")  # read the workbook itself

INSTRUCTIONS = (
    "These tools read and edit the workbook the user has open in gridcalc, "
    "including unsaved changes. Start with describe_workbook. Every result carries the workbook's "
    "revision. An edit must name the revision it is based on; if the workbook has changed since, "
    "the edit is refused and the changed cells are listed, so check them before editing again. "
    "If there are several sheets, an edit must name the sheet of each cell, as Plan!A1, since the "
    "user can switch the active one. The user sees each edit at once and can undo it. Only the "
    "user can save. If a call says access is off, ask the user to turn it on." + STYLE
)
NOT_SHARED = (
    "no workbook is shared: ask the user to open it in gridcalc-web and set Agent access "
    "in the toolbar"
)


class Host(Protocol):
    """What the tools need of the app that holds the workbook."""

    _lock: threading.RLock
    _g: Grid
    _undo: UndoManager

    def _touch(self) -> dict[str, Any]: ...
    def _revision(self) -> str: ...


class Tools(Protocol):
    """What `Share` serves: a `LiveWorkspace`, or a wrapper around one."""

    tools: dict[str, Tool]
    instructions: str

    def call(self, name: str, args: dict[str, Any]) -> str: ...


class Approval:
    """One question at a time from an agent's thread, answered on the user's."""

    def __init__(self, stopped: Callable[[], bool] = lambda: False) -> None:
        """``stopped`` is polled; once true, the answer is no."""
        self._stopped = stopped
        # id, title, note and text; for a model also its sheet and backend
        self.question: dict[str, Any] | None = None
        self._answered = threading.Event()
        self._allowed = False
        self._asking = threading.Lock()

    def ask(self, sheet: str, backend: str, text: str) -> bool:
        """Show the user a model to run, and wait. No answer in time is a no."""
        return self.put(
            "Let the agent run this model?",
            f"The model on {sheet} ({backend}) is code. It runs in a separate, limited process. "
            "Check that its constraints match your problem: a missing one still gives a result.",
            text,
            sheet=sheet,
            backend=backend,
        )

    def put(self, title: str, note: str, text: str, **more: str) -> bool:
        """Ask the user to allow what ``text`` shows, and wait. No answer in time is a no."""
        with self._asking:
            self._answered.clear()
            self._allowed = False
            self.question = {
                "id": secrets.randbits(31),
                "title": title,
                "note": note,
                "text": text,
                **more,
            }
            deadline = time.monotonic() + ANSWER_S
            while not self._answered.wait(0.1):
                if self._stopped() or time.monotonic() > deadline:
                    break
            self.question = None
            return self._allowed

    def answer(self, question: int, allow: bool) -> None:
        """Answer the pending question, if ``question`` is its id."""
        q = self.question
        if q is not None and q["id"] == question:
            self._allowed = allow
            self.question = None
            self._answered.set()

    def refuse(self) -> None:
        """Answer no to the pending question, if any."""
        if (q := self.question) is not None:
            self.answer(q["id"], False)


class LiveWorkspace(Workspace):
    """The tools over the workbook ``host`` has open."""

    def __init__(
        self,
        host: Host | None,
        approve: Callable[[str, str, str], bool] = lambda sheet, backend, text: False,
        on_edit: Callable[[str, list[tuple[str, int, int]]], None] = lambda tool, cells: None,
    ) -> None:
        super().__init__(".", write=True, models=True)
        self.host = host
        self.access = "off"
        self._approve = approve
        self._on_edit = on_edit
        self._approved: set[str] = set()
        self._calls = threading.Lock()  # the caches below serve one call at a time
        self._tool = ""
        self._last: tuple[UndoEntry, str] | None = None  # the agent's last edit, and its result
        self._turn: list[UndoEntry] | None = None  # this turn's undo steps, at most two
        self.stopped: Callable[[], bool] = lambda: False  # polled while a model runs

    def reset(self) -> None:
        """Forget the workbook, because another one was opened."""
        self.access = "off"
        self._approved.clear()
        self._last = None

    @contextlib.contextmanager
    def turn(self) -> Iterator[None]:
        """Make the edits inside one undo step, except where the user edited in between."""
        self._turn = []
        try:
            yield
        finally:
            if self.host is not None:
                with self.host._lock:
                    self._join_steps(self.host._undo.undo_stack)
            self._turn = None

    def _join_steps(self, stack: list[UndoEntry]) -> None:
        """Drop the turn's second step if it directly follows the first.

        Each is a snapshot of the whole workbook, so the first alone undoes both.
        """
        steps = [e for e in self._turn or () if e in stack]
        if len(steps) == 2 and stack.index(steps[1]) == stack.index(steps[0]) + 1:
            stack.remove(steps[1])
            if self._last is not None and self._last[0] is steps[1]:
                self._last = (steps[0], self._last[1])
            steps.pop()
        self._turn = steps[-1:]

    def call(self, name: str, args: dict[str, Any]) -> str:
        tool = self.tools.get(name)
        if tool is None:
            raise ToolError(f"the app has no tool {name}; its version may differ from the server's")
        with self._calls:
            self._require(tool)
            self._tool = name
            with self.host._lock if name in _DIRECT and self.host else contextlib.nullcontext():
                text = super().call(name, args)
            if not tool.writes:
                self._require(tool)  # turned off, or another workbook opened, meanwhile
            return text

    def _require(self, tool: Tool) -> Host:
        """The app, or a refusal if the user's setting does not allow the call now."""
        if self.access == "off" or self.host is None:
            raise ToolError(NOT_SHARED)
        if tool.writes and self.access != "edit":
            raise ToolError("the user allows reading only; ask them to set Agent access to Edit")
        if self.host._g.mode == Mode.PYTHON:
            raise ToolError("a PYTHON-mode workbook cannot be shared: its formulas are code")
        return self.host

    def _tools(self) -> list[Tool]:
        def on_open(tool: Tool) -> Tool:
            return replace(
                tool,
                properties={k: v for k, v in tool.properties.items() if k not in _FILE_ARGS},
                required=tuple(k for k in tool.required if k not in _FILE_ARGS),
                description=tool.description.replace(" and save the file", "")
                .replace("The file is not changed", "The workbook is not changed")
                .replace("from the file, which is not changed", "from the workbook as it is now")
                .replace(
                    "without a sheet name, a cell is on the active sheet",
                    "name the sheet if the workbook has several",
                )
                .replace("Put the file back", "Put the workbook back"),
                run=lambda args: tool.run({**args, "path": str(_OPEN)}),
            )

        return [on_open(t) for t in super()._tools() if t.name not in _FILE_ONLY]

    # --- the copy ---------------------------------------------------------

    def _path(self, text: str) -> Path:
        return _OPEN

    def _shown(self, path: Path) -> str:
        return "the open workbook"

    def _load(self, path: Path) -> tuple[Book, str]:
        """A copy of the open workbook, or itself for a quick read, and its revision."""
        host = self._require(self.tools[self._tool])
        if self._tool in _DIRECT:  # `call` holds the lock
            self._note(host)
            return Book(host._g), host._revision()
        with tempfile.TemporaryDirectory() as tmp:
            name = os.path.join(tmp, "open.json")
            with host._lock:
                g, rev = host._g, host._revision()
                held = self._books.get(_OPEN)
                if held is not None and held[0] == rev:
                    held[1].grid.active = g.active  # switching sheets is not a change
                    return held[1], rev
                error = g.io_error
                save_workbook(g, name)
                g._on_disk.pop(os.path.realpath(name), None)
                g.io_error = error
                self._note(host)
                trusted = g.python_trusted and not g.withheld_code
                policy = LoadPolicy.trust_all(_loaded(g)) if trusted else LoadPolicy.formulas_only()
            book = Book(load_workbook(name, policy))
        book.stop = lambda: self.stopped()
        book.grid.python_trusted = trusted
        self._books[_OPEN] = (rev, book)
        return book, rev

    def _note(self, host: Host) -> Snapshot | None:
        """The snapshot of the current revision, taken if there is none. Hold the lock."""
        key = (_OPEN, host._revision())
        if key not in self._snaps:
            self._keep(key[1], _snapshot(host._g))
        return self._snaps[key]

    def _keep(self, rev: str, snap: Snapshot | None) -> None:
        self._snaps[(_OPEN, rev)] = snap
        while len(self._snaps) > _SNAPSHOTS:
            self._snaps.popitem(last=False)

    # --- editing ----------------------------------------------------------

    def _edit(
        self, args: dict[str, Any], change: Callable[[Book], dict[str, Any]]
    ) -> dict[str, Any]:
        """Apply ``change`` to the open workbook as one undo step."""
        base = args["base_revision"]
        host = self._require(self.tools[self._tool])
        with host._lock:
            self._require(self.tools[self._tool])  # the user may have turned it off since
            g, rev = host._g, host._revision()
            if rev == base:
                old = self._note(host)
                before = _cell_errors(g) if old is None else _errors_in(old)
                changes = g.changes
                host._undo.save_grid(g)
                entry = host._undo.undo_stack[-1]
                active = g._active
                try:
                    out = change(Book(g))
                    g.recalc()
                    new = _snapshot(g)
                    now = _cell_errors(g) if new is None else _errors_in(new)
                except BaseException:
                    host._undo.rollback(g)
                    g.changes = changes  # as it was, so the agent's revision still holds
                    raise
                g.active = next((i for i, s in enumerate(g.sheets) if s is active), 0)
                host._touch()
                after = host._revision()
                self._keep(after, new)
                self._last = (entry, after)
                if self._turn is not None:
                    # The latest stays apart until the next, so `undo_edit` can take it back.
                    self._join_steps(host._undo.undo_stack)
                    self._turn.append(entry)
                if old is not None and new is not None:
                    text = {k: v[0] or v[1] for k, v in new.items()}
                    was = {k: v[0] or v[1] for k, v in old.items()}
                    cells = [k for k in {**was, **text} if was.get(k) != text.get(k)]
                else:
                    cells = []
                self._on_edit(self._tool, cells)
        if rev != base:  # off the lock: listing the changes may load a copy
            raise ToolError(self._conflict(_OPEN, base, rev))
        fresh = {k: v for k, v in now.items() if k not in before}
        out = {"revision": after, **out, "errors": len(now)}
        if fresh:
            out["new_errors"] = dict(list(fresh.items())[:MAX_LISTED])
        return out

    def _need_sheet(self, book: Book, what: str) -> None:
        """Refuse it: the user may have switched sheets since the agent read, which is no edit."""
        names = book.grid.sheet_names()
        if len(names) > 1:
            raise ToolError(
                f"not written: {what} names no sheet, and the workbook has several "
                f"({', '.join(names[:MAX_LISTED])}). Name the sheet: for a cell or range, "
                "as Plan!A1 or 'My Sheet'!A1; for a model or a command without a range, in sheet."
            )

    def _check_formula(self, g: Grid, text: str) -> None:
        """Refuse a call to the workbook's Python while the user allows reading only."""
        if self.access != "edit" and _calls_python(text):
            raise ToolError(
                "py. functions run the workbook's Python; the user allows reading only, so ask "
                "them to set Agent access to Edit"
            )

    def _undo_edit(self, args: dict[str, Any]) -> dict[str, Any]:
        base = args["base_revision"]
        host = self._require(self.tools[self._tool])
        with host._lock:
            self._require(self.tools[self._tool])
            rev = host._revision()
            if rev == base:
                stack = host._undo.undo_stack
                if self._last is None or self._last[1] != rev or stack[-1:] != [self._last[0]]:
                    raise ToolError("nothing to undo: the last change was not yours")
                host._undo.undo(host._g)
                host._touch()
                self._last = None
                self._on_edit(self._tool, [])
                return {"revision": host._revision()}
        raise ToolError(self._conflict(_OPEN, base, rev))

    # --- models -----------------------------------------------------------

    def _before_model(self, book: Book, sheet: str | None) -> None:
        """Ask the user before the first run of each model text."""
        with book._on_sheet(sheet):
            sh = book.grid._active
            if not sh.model_text.strip():
                return  # the run says so
            key = hashlib.sha256(f"{sh.model_backend}\0{sh.model_text}".encode()).hexdigest()
            if key in self._approved:
                return
            if not self._approve(sh.name, sh.model_backend, sh.model_text):
                raise ToolError(
                    "the user did not allow this model to run; ask them before trying again"
                )
            self._approved.add(key)


def _errors_in(snap: Snapshot) -> dict[str, str]:
    """As `_cell_errors`, from a snapshot."""
    return {
        _at(*k): value["error"]
        for k, (text, value) in snap.items()
        if text.startswith("=") and _is_error(value)
    }


def _calls_python(formula: str) -> bool:
    """Whether ``formula`` calls a function of the workbook's code block."""
    try:
        todo: list[Any] = [parse(formula.removeprefix("="), pow_right=True)]
    except FormulaError:
        return False  # so it does not run either
    while todo:
        node = todo.pop()
        if isinstance(node, PyCall):
            return True
        if isinstance(node, tuple):
            todo += node
        elif is_dataclass(node):
            todo += [getattr(node, f.name) for f in fields(node)]
    return False


def _loaded(g: Grid) -> list[str]:
    """The modules ``g`` asks for that the app has loaded, so not those the user declined."""
    out = []
    for spec in g.requires:
        name = _parse_requirement(spec)[0]
        if name in sys.modules and MODULE_ALIASES.get(name, name.split(".")[-1]) in g._eval_globals:
            out.append(spec)
    return out


# --- the connection ---------------------------------------------------------


def _directory() -> Path:
    return Path(os.environ.get("GRIDCALC_LIVE_DIR") or Path.home() / ".gridcalc")


def _address(where: Path | None = None) -> str:
    """The socket's path, in a directory no other user can open. Raises ``OSError``."""
    if sys.platform == "win32":
        raise OSError("agent access to the open workbook is not available on Windows yet")
    where = where or _directory()
    where.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = where.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise OSError(f"{where} must be a directory only you can open (chmod 700)")
    return str(where / "app.sock")


def _ask(message: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
    with Client(_address(), "AF_UNIX") as conn:
        conn.send_bytes(json.dumps(message).encode())
        if not conn.poll(timeout):
            raise InUse("another gridcalc window is sharing its workbook, but does not answer")
        reply = json.loads(conn.recv_bytes())
    return reply if isinstance(reply, dict) else {}


class Share:
    """Serves a `LiveWorkspace` to `Relay` until closed."""

    def __init__(self, workspace: Tools, where: Path | None = None) -> None:
        """``where`` is a private directory for the socket, by default the one all apps share."""
        self.workspace = workspace
        address = _address(where)
        if os.path.exists(address):
            with contextlib.suppress(OSError, EOFError, ValueError):
                if _ask({"ping": True}, 3.0).get("ok"):
                    raise InUse("another gridcalc window is sharing its workbook")
            os.unlink(address)  # left by an app that did not exit cleanly
        self._listener = Listener(address, "AF_UNIX")
        self._address = address
        self._closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self._closed:
            try:
                conn = self._listener.accept()
            except (OSError, EOFError):
                continue  # a peer that left at once, or `close`
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: Connection) -> None:
        with contextlib.suppress(OSError, EOFError), conn:
            if self._closed:
                return
            conn.send_bytes(json.dumps(self._answer(conn.recv_bytes())).encode())

    def _answer(self, raw: bytes) -> dict[str, Any]:
        try:
            msg = json.loads(raw)
            if msg.get("ping"):
                return {"ok": True}
            return {"text": self.workspace.call(str(msg["tool"]), dict(msg["args"]))}
        except ToolError as exc:
            return {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- one bad call must not end the share
            return {"error": f"{type(exc).__name__}: {exc}"}

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(OSError):  # wakes `accept`, which close alone does not
            Client(self._address, "AF_UNIX").close()
        with contextlib.suppress(OSError):
            self._listener.close()


class InUse(Exception):
    """Another window is sharing its workbook."""


class Relay:
    """The workspace of `gridcalc-mcp --app`: lists the tools, and sends each call to the app."""

    instructions = INSTRUCTIONS

    def __init__(self) -> None:
        # The agent lists the tools when it starts, which may be before the app does.
        self.tools = LiveWorkspace(None).tools

    def call(self, name: str, args: dict[str, Any]) -> str:
        try:
            reply = _ask({"tool": name, "args": args})
        except (FileNotFoundError, ConnectionRefusedError):
            raise ToolError(NOT_SHARED) from None
        except (OSError, EOFError, ValueError) as exc:
            raise ToolError(f"the app did not answer: {exc or type(exc).__name__}") from exc
        if "text" not in reply:
            raise ToolError(str(reply.get("error", "the app sent no result")))
        return str(reply["text"])


__all__ = ["ACCESS", "InUse", "LiveWorkspace", "Relay", "Share"]
