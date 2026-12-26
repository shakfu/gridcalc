"""``:``-command implementations and the command dispatcher.

Everything reachable from a colon command lives here: the ``cmd_*`` handlers,
the interactive cursor commands (move / replicate / range-select), the
file-trust prompt, and ``cmdexec`` which dispatches a typed command line.
"""

from __future__ import annotations

import contextlib
import curses
import importlib.util
import os
import shlex
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from .. import commands as shared
from ..config import AGENT_PROVIDERS
from ..engine import (
    FORMULA,
    MAXCODE,
    MAXIN,
    NCOL,
    NROW,
    Grid,
    _is_dataframe,
    col_name,
    ref,
)
from ..loader import load_into, needs_trust, save_losses, save_workbook
from ..sandbox import (
    WHOLE_MODULE_WARNING,
    FileInfo,
    LoadPolicy,
    _parse_requirement,
    classify_module,
)
from . import _state
from .render import CP_CHROME, CP_CURSOR, CP_ERROR, CP_GUTTER, CP_LOCKED, draw
from .solve import cmd_goal, cmd_opt
from .undo import UndoManager
from .widgets import _line_input, pager, prompt_filename, select_from_list, show_error

if TYPE_CHECKING:
    from .ask import Panel

# Selection passed through to commands that act on it; most ignore it.
_Sel = tuple[int, int, int, int] | None


def _arrow_move(g: Grid, ch: int) -> None:
    """Move the cursor one cell for an arrow keypress, clamped to the grid."""
    if ch == curses.KEY_UP and g.cr > 0:
        g.cr -= 1
    elif ch == curses.KEY_DOWN and g.cr < NROW - 1:
        g.cr += 1
    elif ch == curses.KEY_LEFT and g.cc > 0:
        g.cc -= 1
    elif ch == curses.KEY_RIGHT and g.cc < NCOL - 1:
        g.cc += 1


def movecmd(stdscr: curses.window, g: Grid, undo: UndoManager) -> None:
    origc, origr = g.cc, g.cr
    src = f"{col_name(origc)}{origr + 1}"
    # Snapshot at the first swap, so a move cancelled before it starts leaves
    # the undo and redo stacks alone.
    saved = False

    def snapshot() -> None:
        nonlocal saved
        if not saved:
            undo.save_grid(g)
            saved = True

    while True:
        draw(stdscr, g, "MOVE", "")
        if g.cc == origc and g.cr == origr:
            stdscr.addnstr(1, 0, f"Source: {src}  (move cursor, Esc cancel)", curses.COLS - 1)
        else:
            stdscr.addnstr(
                1,
                0,
                f"{src}...{col_name(g.cc)}{g.cr + 1}  (Enter confirm, Esc cancel)",
                curses.COLS - 1,
            )
        stdscr.clrtoeol()
        stdscr.refresh()
        k = stdscr.getch()
        if k == 27:
            if g.cc != origc:
                while g.cc < origc:
                    g.swapcol(g.cc, g.cc + 1)
                    g.cc += 1
                while g.cc > origc:
                    g.swapcol(g.cc, g.cc - 1)
                    g.cc -= 1
            else:
                while g.cr < origr:
                    g.swaprow(g.cr, g.cr + 1)
                    g.cr += 1
                while g.cr > origr:
                    g.swaprow(g.cr, g.cr - 1)
                    g.cr -= 1
            g.recalc()
            if saved:
                undo.discard_last()
            break
        elif k in (10, 13, curses.KEY_ENTER):
            if g.cc != origc or g.cr != origr:
                g.dirty = 1
            elif saved:
                undo.discard_last()
            g.recalc()
            break
        elif k == curses.KEY_UP and g.cc == origc:
            lo = g.tr if g.tr > 0 else 0
            if g.cr > lo:
                snapshot()
                g.swaprow(g.cr, g.cr - 1)
                g.cr -= 1
        elif k == curses.KEY_DOWN and g.cc == origc:
            if g.cr < NROW - 1:
                snapshot()
                g.swaprow(g.cr, g.cr + 1)
                g.cr += 1
        elif k == curses.KEY_LEFT and g.cr == origr:
            lo = g.tc if g.tc > 0 else 0
            if g.cc > lo:
                snapshot()
                g.swapcol(g.cc, g.cc - 1)
                g.cc -= 1
        elif k == curses.KEY_RIGHT and g.cr == origr:
            if g.cc < NCOL - 1:
                snapshot()
                g.swapcol(g.cc, g.cc + 1)
                g.cc += 1


def selectrange(
    stdscr: curses.window,
    g: Grid,
    prompt: str,
    ac: int,
    ar: int,
) -> tuple[int, int, int, int] | None:
    buf = ""
    typed = False
    g.cc = ac
    g.cr = ar
    while True:
        if typed:
            rng = f"{buf}_"
        else:
            c1 = min(ac, g.cc)
            r1 = min(ar, g.cr)
            c2 = max(ac, g.cc)
            r2 = max(ar, g.cr)
            rng = g.fmtrange(c1, r1, c2, r2)
        draw(stdscr, g, "REPL", "")
        stdscr.addnstr(1, 0, f"{prompt} {rng}", curses.COLS - 1)
        stdscr.clrtoeol()
        stdscr.refresh()
        ch = stdscr.getch()
        if ch == 27:
            return None
        if ch in (10, 13, curses.KEY_ENTER):
            if typed:
                r = ref(buf)
                if not r:
                    return None
                n, c1, r1 = r
                c2, r2 = c1, r1
                rest = buf[n:]
                sep = 3 if rest.startswith("...") else 1 if rest.startswith(":") else 0
                if sep:
                    r3 = ref(rest[sep:])
                    if not r3:
                        return None
                    _, c2, r2 = r3
            else:
                c1 = min(ac, g.cc)
                r1 = min(ar, g.cr)
                c2 = max(ac, g.cc)
                r2 = max(ar, g.cr)
            if c1 > c2:
                c1, c2 = c2, c1
            if r1 > r2:
                r1, r2 = r2, r1
            return (c1, r1, c2, r2)
        elif ch in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_LEFT, curses.KEY_RIGHT):
            typed = False
            buf = ""
            _arrow_move(g, ch)
        elif ch in (curses.KEY_BACKSPACE, 127, 8):
            typed = True
            buf = buf[:-1]
        elif 32 <= ch < 127:
            typed = True
            buf += chr(ch).upper()


def replcmd(stdscr: curses.window, g: Grid, undo: UndoManager) -> None:
    origc, origr = g.cc, g.cr
    result = selectrange(stdscr, g, "Source:", origc, origr)
    if not result:
        return
    sc1, sr1, sc2, sr2 = result
    sw = sc2 - sc1 + 1
    sh = sr2 - sr1 + 1
    srcstr = g.fmtrange(sc1, sr1, sc2, sr2)
    g.cc, g.cr = sc1, sr1

    buf = ""
    typed = False
    while True:
        tgt = f"{buf}_" if typed else g.fmtrange(g.cc, g.cr, g.cc + sw - 1, g.cr + sh - 1)
        draw(stdscr, g, "REPL", "")
        stdscr.addnstr(1, 0, f"{srcstr} to: {tgt}", curses.COLS - 1)
        stdscr.clrtoeol()
        stdscr.refresh()
        ch = stdscr.getch()
        if ch == 27:
            return
        if ch in (10, 13, curses.KEY_ENTER):
            if typed:
                r = ref(buf)
                if not r:
                    return
                _, tc1, tr1 = r
            else:
                tc1, tr1 = g.cc, g.cr
            undo.save_grid(g)
            for ri in range(sh):
                for ci in range(sw):
                    g.replicatecell(sc1 + ci, sr1 + ri, tc1 + ci, tr1 + ri)
            g.recalc()
            g.dirty = 1
            return
        elif ch in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_LEFT, curses.KEY_RIGHT):
            typed = False
            buf = ""
            _arrow_move(g, ch)
        elif ch in (curses.KEY_BACKSPACE, 127, 8):
            typed = True
            buf = buf[:-1]
        elif len(buf) < MAXIN - 1 and 32 <= ch < 127:
            typed = True
            buf += chr(ch).upper()


def _confirm(stdscr: curses.window, question: str) -> bool:
    """Ask a y/N question on the status line; only y or Y confirms."""
    stdscr.addnstr(curses.LINES - 1, 0, f"{question} (y/N)", curses.COLS - 1)
    stdscr.clrtoeol()
    stdscr.refresh()
    return stdscr.getch() in (ord("y"), ord("Y"))


def _drops_question(fn: str, lost: list[str]) -> str:
    """ "<file> drops a, b and N more. Save?", fitted to the status line."""
    head, tail = f"{os.path.basename(fn)} drops ", ". Save?"
    room = curses.COLS - 1 - len(" (y/N)") - len(head) - len(tail)
    shown: list[str] = []
    for i, item in enumerate(lost):
        more = f" and {len(lost) - i} more"
        if shown and len(", ".join([*shown, item])) + len(more) > room:
            return head + ", ".join(shown) + more + tail
        shown.append(item)
    return head + ", ".join(shown) + tail


def cmd_quit(stdscr: curses.window, g: Grid) -> bool:
    return not g.dirty or _confirm(stdscr, "Unsaved changes. Quit anyway?")


def _discard_ok(stdscr: curses.window, g: Grid) -> bool:
    """Whether replacing the workbook may drop unsaved changes."""
    return not g.dirty or _confirm(stdscr, "Unsaved changes. Discard them?")


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _overwrite_ok(stdscr: curses.window, g: Grid, fn: str) -> bool:
    """Whether saving to ``fn`` may replace a change someone else made to it."""
    return not g.changed_on_disk(fn) or _confirm(
        stdscr, f"{os.path.basename(fn)} was changed by another program. Overwrite?"
    )


def _do_save(stdscr: curses.window, g: Grid, args: str) -> bool:
    """Shared save logic. Returns True on success, False on failure/cancel."""
    fn = args.strip() if args.strip() else g.filename
    if not fn:
        fn = prompt_filename(stdscr, "Save as: ")
        if not fn:
            return False
    if g.changed_on_disk(fn):
        if not _overwrite_ok(stdscr, g, fn):
            return False
    elif (
        os.path.exists(fn)
        and not (g.filename and _same_file(fn, g.filename))
        and not _confirm(stdscr, f"{fn} exists. Overwrite?")
    ):
        return False
    lost = save_losses(g, fn)
    if lost and not _confirm(stdscr, _drops_question(fn, lost)):
        return False
    try:
        save_workbook(g, fn)
    except OSError:
        show_error(stdscr, f"Failed to save: {_io_failure(fn, g)}. Press any key.")
        return False
    g.filename = fn
    g.dirty = 0
    from ..modelrun import check_workbook

    problems = check_workbook(g)
    if problems:
        pager(stdscr, f"Saved. Model problems ({len(problems)})", problems)
    return True


def cmd_save(stdscr: curses.window, g: Grid, args: str) -> bool:
    _do_save(stdscr, g, args)
    return False


def cmd_savequit(stdscr: curses.window, g: Grid, args: str) -> bool:
    return _do_save(stdscr, g, args)


def _editor_command(editor: str, path: str, windows: bool = os.name == "nt") -> str | list[str]:
    """Build the command that opens ``path`` in ``editor``, which may carry arguments.

    Raises ValueError when ``editor`` is badly quoted.
    """
    if windows:
        # Windows parses its own command line; POSIX shlex drops the backslashes in C:\x.
        return f"{editor} {subprocess.list2cmdline([path])}"
    return [*(shlex.split(editor) or ["vi"]), path]


def cmd_edit(stdscr: curses.window, g: Grid) -> bool:
    content = _edit_text(stdscr, g.code, "code block")
    if content is not None and content != g.code:
        g.code = content
        g.dirty = 1
        g.recalc()
    return False


def cmd_model(stdscr: curses.window, g: Grid, undo: UndoManager, args: str = "") -> bool:
    """Edit the active sheet's model text in $EDITOR, or set its backend."""
    from ..modelrun import BACKENDS, check_model, set_backend

    sh = g._active
    parts = args.split()
    if parts and parts[0] == "backend":
        if len(parts) == 1:
            show_error(stdscr, f"model backend: {sh.model_backend} (one of {', '.join(BACKENDS)})")
            return False
        if parts[1] not in BACKENDS:
            show_error(stdscr, f"model backend must be one of {', '.join(BACKENDS)}")
            return False
        if parts[1] != sh.model_backend:
            undo.save_model(g)
            set_backend(sh, parts[1])
            g.dirty = 1
        problems = check_model(g) if sh.model_text.strip() else []
        if problems:
            pager(stdscr, f"Model problems ({len(problems)})", problems)
        return False
    if parts:
        show_error(
            stdscr,
            "usage: :model  or  :model backend [builtin|pulp|pyomo|gmpl|cpsat|minizinc]"
            "  (:provider sets the AI model)",
        )
        return False
    # The suffix picks the editor's highlighting: GMPL is a `.mod` file.
    suffix = {"gmpl": ".mod", "minizinc": ".mzn"}.get(sh.model_lang, ".py")
    content = _edit_text(stdscr, sh.model_text, "model", suffix)
    if content is None or content == sh.model_text:
        return False
    undo.save_model(g)
    sh.model_text = content
    g.dirty = 1
    problems = check_model(g) if content.strip() else []
    if problems:
        pager(stdscr, f"Model problems ({len(problems)})", problems)
    return False


class SolveRun:
    """A `:solve` running on a worker thread while the main loop keeps drawing."""

    def __init__(self, job: Any, undo: UndoManager) -> None:
        import threading

        self.job = job
        self.undo = undo
        self.thread = threading.Thread(target=job.run, daemon=True)
        self.thread.start()

    def elapsed(self) -> int:
        import time

        return int(time.monotonic() - self.job.started)


def cmd_solve(stdscr: curses.window, g: Grid, undo: UndoManager) -> bool:
    """Start the active sheet's model; the main loop writes its results when it ends."""
    import atexit

    from ..modelrun import ModelError, ModelJob

    if _state.solve is not None:
        show_error(stdscr, "a model is already running; :cancel stops it")
        return False
    try:
        job = ModelJob(g)
    except ModelError as exc:
        pager(stdscr, "Solve failed", exc.lines())
        return False
    _state.solve = SolveRun(job, undo)
    atexit.register(job.cancel)  # quitting mid-solve must not orphan the child
    return False


def cmd_cancel(stdscr: curses.window) -> bool:
    if _state.solve is None:
        if _state.ask is not None and _state.ask.running:
            _state.ask.session.stop()
            return False
        show_error(stdscr, "no model is running")
        return False
    _state.solve.job.cancel()
    return False


def finish_solve(stdscr: curses.window, g: Grid) -> None:
    """Write a finished `:solve`'s results and show them. Called from the main loop."""
    from ..modelrun import ModelError

    run = _state.solve
    if run is None or run.thread.is_alive():
        return
    _state.solve = None
    try:
        res = run.job.apply(g, run.undo)
    except ModelError as exc:
        pager(stdscr, "Solve failed", exc.lines())
        return
    if res.written:
        g.dirty = 1
    pager(stdscr, "Solve", [res.summary(), *res.log.splitlines()])


def solve_indicator() -> str:
    """``SOLVING 3s :cancel``, then the model's latest output line, if any."""
    run = _state.solve
    if run is None:
        return ""
    lines = run.job.output()[-500:].splitlines()
    last = lines[-1].strip()[:40] if lines else ""
    return f"SOLVING {run.elapsed()}s :cancel" + (f"  {last}" if last else "")


def cmd_ask(stdscr: curses.window, g: Grid, undo: UndoManager, args: str, sel: _Sel) -> bool:
    """Open the agent panel, or return to it, with ``args`` as the message."""
    _agent_panel(g, undo).focus(stdscr, args, sel)
    return False


def cmd_provider(stdscr: curses.window, g: Grid, undo: UndoManager, args: str, sel: _Sel) -> bool:
    """Choose who answers `:ask`, and show the panel, which says where messages go."""
    provider, *model = args.split() or [""]
    if len(model) > 1:
        show_error(stdscr, "usage: :provider [name] [model]")
        return False
    if provider and provider not in AGENT_PROVIDERS:
        show_error(stdscr, f"provider must be one of {', '.join(AGENT_PROVIDERS)}")
        return False
    panel = _agent_panel(g, undo)
    if provider:
        panel.choose(provider, None if not model else "" if model[0] == "default" else model[0])
    panel.focus(stdscr, "", sel)
    return False


def _agent_panel(g: Grid, undo: UndoManager) -> Panel:
    from .ask import Panel

    if _state.ask is None:
        _state.ask = Panel(g, undo, _state._cfg)
    return cast("Panel", _state.ask)


def end_ask() -> None:
    """End the conversation, because another workbook was opened."""
    if _state.ask is not None:
        _state.ask.new()


def cmd_showmodel(stdscr: curses.window, g: Grid) -> bool:
    if not g.data_items:
        show_error(stdscr, "no data items; :item defines one")
        return False
    _state.show_model = not _state.show_model
    return False


def _edit_text(stdscr: curses.window, text: str, what: str, suffix: str = ".py") -> str | None:
    """``text`` after editing in $EDITOR, or None if the editor failed."""
    editor = os.environ.get("EDITOR") or _state._cfg.editor or "vi"
    try:
        _editor_command(editor, "")
    except ValueError as exc:
        show_error(stdscr, f"Bad editor command {editor!r}: {exc}")
        return None
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=suffix, delete=False) as f:
        f.write(text)
        tmppath = f.name
    try:
        curses.def_prog_mode()
        curses.endwin()
        err = ""
        try:
            rc = subprocess.run(_editor_command(editor, tmppath), check=False).returncode
        except OSError as exc:
            rc, err = -1, f"Cannot run editor {editor!r}: {exc.strerror or exc}"
        finally:
            curses.reset_prog_mode()
            stdscr.refresh()
        if err:
            show_error(stdscr, err)
            return None
        if rc != 0:
            show_error(stdscr, f"Editor exited with status {rc}; {what} unchanged.")
            return None
        with open(tmppath, encoding="utf-8") as f:
            return f.read()[:MAXCODE]
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmppath)


def _view_code_block(stdscr: curses.window, code: str) -> None:
    """Pager for the trust-prompt code preview."""
    lines = code.splitlines() or [""]
    pager(stdscr, f"Code block ({len(lines)} lines):", lines)


def trust_prompt(stdscr: curses.window, filename: str, info: FileInfo) -> LoadPolicy | None:
    """Curses-based trust prompt for loading files with code or requires.

    Returns a LoadPolicy, or None if the user cancels.
    """
    while True:
        stdscr.erase()
        stdscr.attron(curses.A_BOLD)
        stdscr.addnstr(0, 0, f"Loading: {os.path.basename(filename)}", curses.COLS - 1)
        stdscr.attroff(curses.A_BOLD)

        y = 2
        cells_str = f"  Cells: {info.cell_count} ({info.formula_count} formulas)"
        stdscr.addnstr(y, 0, cells_str, curses.COLS - 1)
        y += 1

        if info.requires:
            mods = ", ".join(info.requires)
            stdscr.addnstr(y, 0, f"  Requires: {mods}", curses.COLS - 1)
            y += 1
            if info.blocked_modules:
                stdscr.attron(curses.color_pair(CP_ERROR))
                blocked = f"  Blocked:  {', '.join(info.blocked_modules)}"
                stdscr.addnstr(y, 0, blocked, curses.COLS - 1)
                stdscr.attroff(curses.color_pair(CP_ERROR))
                y += 1
            if info.side_effect_modules:
                stdscr.attron(curses.color_pair(CP_LOCKED))
                # Handed over whole: a module object reaches every module it imported.
                io_mods = f"  Unrestricted: {', '.join(info.side_effect_modules)}"
                stdscr.addnstr(y, 0, io_mods, curses.COLS - 1)
                y += 1
                stdscr.addnstr(y, 0, f"                {WHOLE_MODULE_WARNING}", curses.COLS - 1)
                stdscr.attroff(curses.color_pair(CP_LOCKED))
                y += 1
            if info.unknown_modules:
                # Shown on its own line because "not on any list" is a risk
                # statement, not the absence of one: an unclassified module
                # is unreviewed, not known-safe.
                stdscr.attron(curses.color_pair(CP_LOCKED))
                unk = f"  Unknown:  {', '.join(info.unknown_modules)}"
                stdscr.addnstr(y, 0, unk, curses.COLS - 1)
                stdscr.attroff(curses.color_pair(CP_LOCKED))
                y += 1

        if info.has_code:
            stdscr.addnstr(y, 0, f"  Code:     {info.code_lines} lines", curses.COLS - 1)
            y += 1

        if info.python_formulas:
            msg = "  Formulas run as Python (PYTHON mode); [f] leaves them unevaluated"
            stdscr.addnstr(y, 0, msg, curses.COLS - 1)
            y += 1

        y += 1
        prompt = "[a]pprove  [f]ormulas only"
        if info.unknown_modules:
            prompt += "  [u] approve incl. unknown"
        if info.has_code:
            prompt += "  [v]iew code"
        prompt += "  [c]ancel"
        stdscr.addnstr(y, 0, f"  {prompt}", curses.COLS - 1)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch == ord("a") or (ch == ord("u") and info.unknown_modules):
            # `a` approves what the lists vouch for. Loading an unclassified
            # module is a second, deliberate answer (`u`) rather than a
            # by-product of approving the file: the blocklist names only the
            # dangers known when it was written, so "not blocked" was never
            # the same claim as "safe".
            allow_unknown = ch == ord("u")
            approved = [
                m for m in info.requires if classify_module(_parse_requirement(m)[0]) != "blocked"
            ]
            return LoadPolicy(
                load_code=True,
                approved_modules=approved,
                allow_unknown=allow_unknown,
                digest=info.digest,
            )
        elif ch == ord("f"):
            return LoadPolicy.formulas_only()
        elif ch == ord("v") and info.has_code:
            _view_code_block(stdscr, info.code_preview)
            continue
        elif ch == ord("c") or ch == 27:
            return None


def cmd_open(stdscr: curses.window, g: Grid, undo: UndoManager, args: str) -> bool:
    fn = args.strip() if args.strip() else None
    if not fn:
        fn = prompt_filename(stdscr, "Open: ", g.filename)
        if not fn:
            return False

    if not os.path.isfile(fn):
        show_error(stdscr, f"Failed to read: {fn}. Press any key.")
        return False
    if not _discard_ok(stdscr, g):
        return False

    # None for xlsx, csv, a file with no code, or the sandbox off; `load_into`
    # then picks the policy that needs no prompt.
    policy = None
    info = needs_trust(fn)
    if info is not None:
        policy = trust_prompt(stdscr, fn, info)
        if policy is None:
            return False

    # No pre-clear: a failed load leaves the open workbook as it was.
    try:
        load_into(g, fn, policy)
    except OSError as exc:
        show_error(stdscr, f"Failed to load: {exc}. Press any key.")
        return False
    except Exception as exc:  # noqa: BLE001
        # A recalc over file-supplied formulas can raise; an uncaught
        # exception tears down curses and the user's unsaved sheet with it.
        show_error(stdscr, f"Failed to load: {fn} ({type(exc).__name__}). Press any key.")
        return False
    g.dirty = 0
    undo.clear()
    end_ask()
    show_load_warnings(stdscr, g)
    return False


def show_load_warnings(stdscr: curses.window, g: Grid) -> None:
    """Report what the last load could not import, if anything."""
    if g.load_warnings:
        show_error(stdscr, "Warning: " + "; ".join(g.load_warnings) + ". Press any key.")


def _io_failure(fn: str, g: Grid) -> str:
    return f"{fn}" + (f" ({g.io_error})" if g.io_error else "")


def cmd_clear(stdscr: curses.window, g: Grid, undo: UndoManager) -> bool:
    if _confirm(stdscr, "Clear entire sheet?"):
        undo.save_grid(g)
        g.clear_all()
        g.dirty = 1
    return False


_FORMAT_OPTIONS = [
    ("b", "Bold", "Toggle bold text"),
    ("u", "Underline", "Toggle underline text"),
    ("i", "Italic", "Toggle italic text"),
    ("$", "Dollar", "Dollar sign, 2 decimal places (99.50)"),
    ("%", "Percent", "Percentage, 2 decimal places (25.00%)"),
    ("I", "Integer", "Truncate to whole number (1234)"),
    (",", "Comma", "Comma thousands, no decimals (1,234,567)"),
    ("*", "Bar chart", "Asterisks proportional to value"),
    ("L", "Left align", "Left-align cell content"),
    ("R", "Right align", "Right-align cell content"),
    ("G", "General", "Default number format"),
    ("D", "Use global", "Use the global default format"),
]


def _resolve_fmt(stdscr: curses.window, args: str) -> str | None:
    """Resolve a format argument, prompting interactively if empty.

    Returns the format string, or None if cancelled.
    """
    if args:
        return args

    sel_idx = 0
    while True:
        stdscr.erase()
        stdscr.attron(curses.A_BOLD)
        stdscr.addnstr(0, 0, " Format", curses.COLS - 1)
        stdscr.attroff(curses.A_BOLD)

        for idx, (key, name, desc) in enumerate(_FORMAT_OPTIONS):
            y = idx + 2
            if y >= curses.LINES - 2:
                break
            if idx == sel_idx:
                stdscr.attron(curses.color_pair(CP_CURSOR) | curses.A_BOLD)
            label = f"  {key:>2}  {name:<14} {desc}"
            stdscr.addnstr(y, 0, label, curses.COLS - 1)
            if idx == sel_idx:
                stdscr.attroff(curses.color_pair(CP_CURSOR) | curses.A_BOLD)

        footer_y = min(len(_FORMAT_OPTIONS) + 3, curses.LINES - 1)
        stdscr.addnstr(
            footer_y,
            0,
            "  Enter: apply  Esc: cancel  or type a Python spec (e.g. ,.2f)",
            curses.COLS - 1,
        )
        stdscr.refresh()

        ch = stdscr.getch()
        if ch == 27:
            return None
        elif ch == curses.KEY_UP and sel_idx > 0:
            sel_idx -= 1
        elif ch == curses.KEY_DOWN and sel_idx < len(_FORMAT_OPTIONS) - 1:
            sel_idx += 1
        elif ch in (10, 13, curses.KEY_ENTER):
            return _FORMAT_OPTIONS[sel_idx][0]
        elif 32 <= ch < 127:
            # Direct key press -- check if it matches a format option
            pressed = chr(ch)
            for key, _, _ in _FORMAT_OPTIONS:
                if pressed == key or pressed == key.lower():
                    return key
            # Otherwise treat the keypress as the start of a Python format spec.
            return _line_input(
                stdscr,
                curses.LINES - 1,
                prefix="  Format spec: ",
                initial=pressed,
                maxlen=31,
                allow_empty=False,
            )
    return None


def cmd_width(stdscr: curses.window, g: Grid, args: str) -> bool:
    s = args.strip() if args else ""
    if not s:
        result = _line_input(
            stdscr,
            curses.LINES - 1,
            prefix="Column width (4-40): ",
            accept=lambda ch, buf: ch.isdigit(),
            allow_empty=False,
        )
        if result is None:
            return False
        s = result
    try:
        w = int(s)
    except ValueError:
        show_error(stdscr, "Invalid width. Use 4-40.")
        return False
    if 4 <= w <= 40:
        if w != g.cw:
            g.cw = w
            g.dirty = 1
    else:
        show_error(stdscr, "Invalid width. Use 4-40.")
    return False


def cmd_view(stdscr: curses.window, g: Grid) -> bool:
    """View the DataFrame or matrix in the current cell as a scrollable table."""
    cl = g.cell(g.cc, g.cr)
    if not cl or cl.matrix is None:
        show_error(stdscr, "No DataFrame/matrix in current cell")
        return False

    matrix = cl.matrix
    is_df = _is_dataframe(matrix)

    if is_df:
        columns = [str(c) for c in matrix.columns]
        nrows, ncols = matrix.shape
        rows: list[list[str]] = []
        for r in range(nrows):
            row: list[str] = []
            for c in range(ncols):
                val = matrix.iloc[r, c]
                try:
                    import pandas as pd  # noqa: I001

                    if pd.isna(val):
                        row.append("")
                        continue
                except (TypeError, ValueError):
                    pass
                if isinstance(val, float):
                    if abs(val) < 1e15 and val == int(val):
                        row.append(str(int(val)))
                    else:
                        row.append(f"{val:g}")
                else:
                    row.append(str(val))
            rows.append(row)
    else:
        # ndarray
        import numpy as _np  # noqa: I001

        if matrix.ndim == 1:
            columns = ["[0]"]
            nrows = matrix.shape[0]
            rows = []
            for r in range(nrows):
                v = matrix[r]
                rows.append([f"{v:g}" if isinstance(v, (int, float)) else str(v)])
        elif matrix.ndim == 2:
            nrows, ncols = matrix.shape
            columns = [f"[{c}]" for c in range(ncols)]
            rows = []
            numtypes = (int, float, _np.integer, _np.floating)
            for r in range(nrows):
                cells: list[str] = []
                for c in range(ncols):
                    v = matrix[r, c]
                    cells.append(f"{v:g}" if isinstance(v, numtypes) else str(v))
                rows.append(cells)
        else:
            show_error(stdscr, f"Cannot display {matrix.ndim}D array as table")
            return False

    # Compute column widths
    col_widths = [len(c) for c in columns]
    for row in rows:
        for i, val in enumerate(row):
            if i < len(col_widths):
                col_widths[i] = max(col_widths[i], len(val))

    # Cap column widths
    col_widths = [min(w, 20) for w in col_widths]
    row_num_width = len(str(len(rows)))

    # Scrollable view
    scroll_r = 0
    scroll_c = 0

    while True:
        stdscr.erase()

        # Title
        label = "DataFrame" if is_df else "ndarray"
        title = f" {label} ({len(rows)}x{len(columns)})"
        if cl.type == FORMULA:
            title += f"  {cl.text}"
        stdscr.attron(curses.A_BOLD)
        stdscr.addnstr(0, 0, title, curses.COLS - 1)
        stdscr.attroff(curses.A_BOLD)

        # Determine visible columns
        vis_cols: list[int] = []
        x = row_num_width + 2
        for ci in range(scroll_c, len(columns)):
            w = col_widths[ci] + 2
            if x + w > curses.COLS:
                break
            vis_cols.append(ci)
            x += w

        # Column headers
        stdscr.attron(curses.color_pair(CP_CHROME) | curses.A_BOLD)
        hdr = " " * (row_num_width + 2)
        for ci in vis_cols:
            hdr += f"{columns[ci]:>{col_widths[ci]}}  "
        stdscr.addnstr(2, 0, hdr, curses.COLS - 1)
        stdscr.attroff(curses.color_pair(CP_CHROME) | curses.A_BOLD)

        # Data rows
        max_vis_rows = curses.LINES - 5
        for ri in range(max_vis_rows):
            data_r = scroll_r + ri
            if data_r >= len(rows):
                break
            y = 3 + ri
            # Row number
            stdscr.attron(curses.color_pair(CP_GUTTER))
            stdscr.addnstr(y, 0, f"{data_r:>{row_num_width}}  ", row_num_width + 2)
            stdscr.attroff(curses.color_pair(CP_GUTTER))
            # Cell values
            line = ""
            for ci in vis_cols:
                val = rows[data_r][ci] if ci < len(rows[data_r]) else ""
                line += f"{val:>{col_widths[ci]}}  "
            stdscr.addnstr(y, row_num_width + 2, line, curses.COLS - row_num_width - 2)

        # Footer
        footer_y = curses.LINES - 1
        pos = f"rows {scroll_r + 1}-{min(scroll_r + max_vis_rows, len(rows))}/{len(rows)}"
        footer = f" {pos}  Arrows: scroll  q/Esc: close"
        stdscr.attron(curses.color_pair(CP_CHROME))
        stdscr.addnstr(footer_y, 0, footer, curses.COLS - 1)
        stdscr.clrtoeol()
        stdscr.attroff(curses.color_pair(CP_CHROME))

        stdscr.refresh()
        ch = stdscr.getch()

        if ch in (27, ord("q")):
            break
        elif ch == curses.KEY_DOWN:
            if scroll_r + max_vis_rows < len(rows):
                scroll_r += 1
        elif ch == curses.KEY_UP and scroll_r > 0:
            scroll_r -= 1
        elif ch == curses.KEY_RIGHT:
            if scroll_c + 1 < len(columns):
                scroll_c += 1
        elif ch == curses.KEY_LEFT and scroll_c > 0:
            scroll_c -= 1
        elif ch == curses.KEY_NPAGE:
            scroll_r = min(scroll_r + max_vis_rows, max(0, len(rows) - max_vis_rows))
        elif ch == curses.KEY_PPAGE:
            scroll_r = max(0, scroll_r - max_vis_rows)
        elif ch == curses.KEY_HOME:
            scroll_r = 0
            scroll_c = 0
        elif ch == curses.KEY_END:
            scroll_r = max(0, len(rows) - max_vis_rows)

    return False


def cmd_sheet(stdscr: curses.window, g: Grid, undo: UndoManager, args: str) -> bool:
    """Multi-sheet management.

    Subcommands:
      :sheet                -> show all sheets (active marked with *)
      :sheet list           -> same as bare :sheet
      :sheet add NAME       -> append a new sheet (does not switch)
      :sheet del NAME       -> remove sheet (refuses last sheet)
      :sheet rename OLD NEW -> rename sheet (rewrites formula text)
      :sheet move NAME N    -> reorder sheet to zero-based index N
      :sheet NAME           -> switch active sheet by name
      :sheet N              -> switch active sheet by zero-based index
    """
    arg = args.strip()
    if not arg or arg == "list":
        names = ", ".join(f"*{s.name}" if i == g.active else s.name for i, s in enumerate(g.sheets))
        show_error(stdscr, f"sheets: {names}")
        return False

    parts = arg.split(None, 2)
    sub = parts[0].lower()

    if sub == "add":
        if len(parts) < 2:
            show_error(stdscr, "usage: :sheet add NAME")
            return False
        undo.save_grid(g)
        try:
            g.add_sheet(parts[1])
        except ValueError as exc:
            undo.discard_last()
            show_error(stdscr, f"sheet add: {exc}")
            return False
        g.dirty = 1
        return False

    if sub in ("del", "delete", "remove", "rm"):
        if len(parts) < 2:
            show_error(stdscr, "usage: :sheet del NAME")
            return False
        undo.save_grid(g)
        try:
            g.remove_sheet(parts[1])
        except (ValueError, KeyError) as exc:
            undo.discard_last()
            show_error(stdscr, f"sheet del: {exc}")
            return False
        g.recalc()
        g.dirty = 1
        return False

    if sub == "move":
        if len(parts) < 3:
            show_error(stdscr, "usage: :sheet move NAME INDEX")
            return False
        name, idx_str = parts[1], parts[2]
        try:
            idx = int(idx_str)
        except ValueError:
            show_error(stdscr, f"sheet move: bad index {idx_str!r}")
            return False
        undo.save_grid(g)
        try:
            g.move_sheet(name, idx)
        except (IndexError, KeyError) as exc:
            undo.discard_last()
            show_error(stdscr, f"sheet move: {exc}")
            return False
        g.recalc()  # a 3D reference spans sheets by position
        g.dirty = 1
        return False

    if sub == "rename":
        if len(parts) < 3:
            show_error(stdscr, "usage: :sheet rename OLD NEW")
            return False
        old, new = parts[1], parts[2]
        undo.save_grid(g)
        try:
            g.rename_sheet(old, new)
        except (ValueError, KeyError) as exc:
            undo.discard_last()
            show_error(stdscr, f"sheet rename: {exc}")
            return False
        g.recalc()  # rename marks the dep graph stale, so this rebuilds it
        g.dirty = 1
        return False

    # Bare arg: switch active sheet by index (numeric) or name.
    target: int | str
    try:
        target = int(arg)
    except ValueError:
        target = arg
    try:
        g.set_active(target)
    except (KeyError, IndexError):
        show_error(stdscr, f"sheet: no such sheet {arg!r}")
    return False


def cmd_sheets(stdscr: curses.window, g: Grid) -> bool:
    """Interactive sheet picker: list every sheet and switch to the chosen one.

    A single-sheet workbook has nothing to choose, so it just reports the lone
    sheet. Otherwise it opens a full-screen list positioned on the active
    sheet; selecting a row switches to it, Esc leaves the active sheet as is.
    """
    if len(g.sheets) <= 1:
        show_error(stdscr, f"sheets: {g._active.name} (only sheet)")
        return False
    items = [f"{i}: {s.name}" for i, s in enumerate(g.sheets)]
    choice = select_from_list(stdscr, "Select sheet", items, initial=g.active)
    if choice is not None and choice != g.active:
        g.set_active(choice)
    return False


def _io_command(
    stdscr: curses.window,
    g: Grid,
    undo: UndoManager,
    args: str,
    *,
    label: str,
    usage: str,
    save_fn: Callable[[str], int],
    load_fn: Callable[[str], int],
    save_ext: str,
    clear_on_load: bool,
    dirty_on_load: bool,
    opens: bool = False,
) -> bool:
    """Shared save/load dispatch for the :csv, :xlsx and :pd commands.

    ``save_fn``/``load_fn`` are the grid's serializers (e.g. ``g.csvsave``).
    The three commands differ only in: the default save extension, whether a
    load clears the grid first, whether a load marks the grid dirty, and
    whether it replaces the whole workbook like `:o` (``opens``: no undo
    entry, history cleared) -- captured by ``save_ext`` / ``clear_on_load`` /
    ``dirty_on_load`` / ``opens``.
    """
    parts = args.strip().split(None, 1)
    if not parts:
        show_error(stdscr, usage)
        return False
    sub = parts[0].lower()
    farg = parts[1].strip() if len(parts) > 1 else ""

    if sub in ("save", "export", "w"):
        fn = farg if farg else None
        if not fn:
            dflt = g.filename.rsplit(".", 1)[0] + save_ext if g.filename else None
            fn = prompt_filename(stdscr, f"{label} save as: ", dflt)
            if not fn:
                return False
        # The same question `:w` asks; xlsx only, since `:csv save` and
        # `:pd save` are exports that drop by design.
        if not _overwrite_ok(stdscr, g, fn):
            return False
        lost = save_losses(g, fn) if save_ext == ".xlsx" else []
        if lost and not _confirm(stdscr, _drops_question(fn, lost)):
            return False
        if save_fn(fn) == 0:
            show_error(stdscr, f"Exported to {fn}")
        else:
            show_error(stdscr, f"Failed to export: {_io_failure(fn, g)}. Press any key.")
        return False

    if sub in ("load", "import", "r"):
        fn = farg if farg else None
        if not fn:
            fn = prompt_filename(stdscr, f"{label} load: ")
            if not fn:
                return False
        if not os.path.isfile(fn):
            show_error(stdscr, f"Failed to load: {fn}. Press any key.")
            return False
        if not _discard_ok(stdscr, g):
            return False
        if not opens:
            undo.save_grid(g)
        if clear_on_load:
            g.clear_all()
        if load_fn(fn) == 0:
            g.recalc()
            if dirty_on_load:
                g.dirty = 1
            if opens:
                undo.clear()
                end_ask()
                show_load_warnings(stdscr, g)
        else:
            if clear_on_load:
                undo.rollback(g)  # put back the sheet the clear removed
            show_error(stdscr, f"Failed to load: {_io_failure(fn, g)}. Press any key.")
        return False

    show_error(stdscr, usage)
    return False


def cmd_pd(stdscr: curses.window, g: Grid, undo: UndoManager, args: str) -> bool:
    """Pandas import/export. Usage: :pd load [file] | :pd save [file]"""
    # pandas is an optional extra. Check before `_io_command`, whose load path
    # clears the sheet before calling `pdload`.
    if importlib.util.find_spec("pandas") is None:
        show_error(stdscr, "pd requires pandas: pip install 'gridcalc[extras]'")
        return False
    return _io_command(
        stdscr,
        g,
        undo,
        args,
        label="pd",
        usage="Usage: pd load [file] | pd save [file]",
        save_fn=g.pdsave,
        load_fn=g.pdload,
        save_ext=".csv",
        clear_on_load=True,
        dirty_on_load=True,
    )


def cmd_xlsx(stdscr: curses.window, g: Grid, undo: UndoManager, args: str) -> bool:
    return _io_command(
        stdscr,
        g,
        undo,
        args,
        label="xlsx",
        usage="Usage: xlsx save [file] | xlsx load [file]",
        save_fn=g.xlsxsave,
        load_fn=g.xlsxload,
        save_ext=".xlsx",
        clear_on_load=False,
        dirty_on_load=False,
        opens=True,
    )


def cmd_csv(stdscr: curses.window, g: Grid, undo: UndoManager, args: str) -> bool:
    return _io_command(
        stdscr,
        g,
        undo,
        args,
        label="CSV",
        usage="Usage: csv save [file] | csv load [file]",
        save_fn=g.csvsave,
        load_fn=g.csvload,
        save_ext=".csv",
        clear_on_load=True,
        dirty_on_load=False,
    )


# Sentinel distinguishing "not a shared command" from "cancelled at a prompt",
# since both would otherwise be None.
_NOT_SHARED: Any = object()

# Terminal shorthands that are the same shared command with the argument baked
# in. `:tv` is `:title v`; there is no reason for the registry to carry four
# near-identical entries just because the keyboard shorthand predates it.
_ARG_ALIASES: dict[str, tuple[str, list[str]]] = {
    "tv": ("title", ["v"]),
    "th": ("title", ["h"]),
    "tb": ("title", ["b"]),
    "tn": ("title", ["n"]),
}


def _resolve_shared_args(
    stdscr: curses.window,
    g: Grid,
    cmd: str,
    args: str,
    sel: tuple[int, int, int, int] | None,
) -> Any:
    """Collect a shared command's arguments the way a terminal collects them.

    Returns the argument list, ``None`` if the user cancelled a prompt, or
    ``_NOT_SHARED`` when the name is not in the registry (so `cmdexec` falls
    through to the view-owned commands).

    This is the whole of what the TUI still owns for these commands: a status
    line prompt, a format picker, a range selector. The operation itself is in
    `gridcalc.commands`.
    """
    alias, prefix = _ARG_ALIASES.get(cmd, (cmd, []))
    found = shared.lookup(alias)
    if found is None:
        return _NOT_SHARED
    # Branch on the *canonical* name: `:f` and `:format` are the same command,
    # and matching on whatever the user typed would skip the prompt for one.
    name = found.name
    argv = prefix + args.split()
    if argv:
        return argv

    # No arguments given: prompt for the ones this command cannot do without.
    if name == "format":
        fmt = _resolve_fmt(stdscr, args)
        return None if fmt is None else [fmt]
    if name == "gformat":
        stdscr.addnstr(curses.LINES - 1, 0, "Global format: L R I G D $ % *", curses.COLS - 1)
        stdscr.clrtoeol()
        stdscr.refresh()
        k = stdscr.getch()
        return [chr(k)] if 32 <= k < 127 else []
    if name == "name":
        entered = _line_input(
            stdscr,
            curses.LINES - 1,
            prefix="Name: ",
            accept=lambda ch, buf: ch.isalpha() or (bool(buf) and (ch.isalnum() or ch == "_")),
            allow_empty=False,
        )
        if entered is None:
            return None
        picked = selectrange(stdscr, g, "Range:", g.cc, g.cr)
        if picked is None:
            return None
        c1, r1, c2, r2 = picked
        return [entered, shared.range_a1(c1, r1, c2, r2)]
    if name == "unname":
        entered = _line_input(stdscr, curses.LINES - 1, prefix="Remove name: ", allow_empty=False)
        return None if entered is None else [entered]
    if name == "title":
        return []  # `:title` with no argument reports its usage via the command
    return argv


def _run_shared(
    stdscr: curses.window,
    g: Grid,
    undo: UndoManager,
    cmd: str,
    argv: list[str],
    sel: tuple[int, int, int, int] | None,
) -> bool:
    """Run a shared command and present its result in the terminal.

    Presentation follows the convention this frontend has always had: a
    failure and a *query* both stop for a keypress so they can be read, while
    a mutation says nothing -- the redrawn grid is the feedback. (The web view
    shows every message, because it has a status bar that does not block; that
    difference is exactly the kind the registry leaves to each frontend.)

    Always returns False: none of the shared commands quit the application.
    """
    name = _ARG_ALIASES.get(cmd, (cmd, []))[0]
    result = shared.run(name, g, undo, argv, sel)
    if result.changed:
        g.dirty = 1
    found = shared.lookup(name)
    title = found.title if found else name
    if result.lines:
        pager(stdscr, f"{title} ({len(result.lines)})", list(result.lines))
    elif not result.ok or result.message and not result.changed:
        show_error(stdscr, result.message)
    return False


@dataclass(frozen=True)
class ViewCommand:
    """A command whose body is terminal interaction, so it is not in the
    shared registry. Dispatch, `:help` and Tab completion all read this table.
    """

    name: str
    group: str
    summary: str
    usage: str
    run: Callable[[curses.window, Grid, UndoManager, str, _Sel], bool]
    aliases: tuple[str, ...] = ()

    @property
    def names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


def _run_move(stdscr: curses.window, g: Grid, undo: UndoManager) -> bool:
    movecmd(stdscr, g, undo)
    return False


def _run_replicate(stdscr: curses.window, g: Grid, undo: UndoManager) -> bool:
    replcmd(stdscr, g, undo)
    return False


VIEW_COMMANDS: tuple[ViewCommand, ...] = (
    ViewCommand(
        "w",
        "File",
        "Save; the extension picks the format",
        ":w [file]",
        lambda s, g, u, a, sel: cmd_save(s, g, a),
        aliases=("save",),
    ),
    ViewCommand(
        "wq", "File", "Save and quit", ":wq [file]", lambda s, g, u, a, sel: cmd_savequit(s, g, a)
    ),
    ViewCommand(
        "q",
        "File",
        "Quit; asks about unsaved changes",
        ":q",
        lambda s, g, u, a, sel: cmd_quit(s, g),
        aliases=("quit",),
    ),
    ViewCommand("q!", "File", "Quit without saving", ":q!", lambda s, g, u, a, sel: True),
    ViewCommand(
        "o",
        "File",
        "Open a workbook",
        ":o file",
        lambda s, g, u, a, sel: cmd_open(s, g, u, a),
        aliases=("open",),
    ),
    ViewCommand(
        "e",
        "File",
        "Edit the code block in $EDITOR",
        ":e",
        lambda s, g, u, a, sel: cmd_edit(s, g),
        aliases=("edit",),
    ),
    ViewCommand(
        "model",
        "Model",
        "Edit the sheet's solver model in $EDITOR, or set what runs it; :solve runs it",
        ":model [backend builtin|pulp|gmpl]",
        lambda s, g, u, a, sel: cmd_model(s, g, u, a),
    ),
    ViewCommand(
        "solve",
        "Model",
        "Run the sheet's model in the background; results are written when it ends",
        ":solve",
        lambda s, g, u, a, sel: cmd_solve(s, g, u),
    ),
    ViewCommand(
        "cancel",
        "Model",
        "Stop the running model, or the agent",
        ":cancel",
        lambda s, g, u, a, sel: cmd_cancel(s),
    ),
    ViewCommand(
        "showmodel",
        "Model",
        "Toggle colouring of data item cells; the status line names the item",
        ":showmodel",
        lambda s, g, u, a, sel: cmd_showmodel(s, g),
    ),
    ViewCommand(
        "clear",
        "Edit",
        "Clear the active sheet",
        ":clear",
        lambda s, g, u, a, sel: cmd_clear(s, g, u),
    ),
    ViewCommand(
        "m",
        "Edit",
        "Move a range",
        ":m",
        lambda s, g, u, a, sel: _run_move(s, g, u),
        aliases=("move",),
    ),
    ViewCommand(
        "r",
        "Edit",
        "Replicate a range",
        ":r",
        lambda s, g, u, a, sel: _run_replicate(s, g, u),
        aliases=("replicate",),
    ),
    ViewCommand(
        "width",
        "Format",
        "Column width in the terminal, 4 to 40",
        ":width <n>",
        lambda s, g, u, a, sel: cmd_width(s, g, a),
    ),
    ViewCommand(
        "sheet",
        "Sheets",
        "Switch to, add, delete, rename or move a sheet",
        ":sheet [name|N|list|add NAME|del NAME|rename OLD NEW|move NAME N]",
        lambda s, g, u, a, sel: cmd_sheet(s, g, u, a),
        aliases=("s",),
    ),
    ViewCommand(
        "sheets",
        "Sheets",
        "Pick a sheet from a list",
        ":sheets",
        lambda s, g, u, a, sel: cmd_sheets(s, g),
    ),
    ViewCommand(
        "csv",
        "Import/export",
        "CSV import or export of the active sheet",
        ":csv save|load [file]",
        lambda s, g, u, a, sel: cmd_csv(s, g, u, a),
    ),
    ViewCommand(
        "xlsx",
        "Import/export",
        "xlsx import or export of the workbook",
        ":xlsx save|load [file]",
        lambda s, g, u, a, sel: cmd_xlsx(s, g, u, a),
    ),
    ViewCommand(
        "pd",
        "Import/export",
        "pandas CSV, TSV or JSON import or export",
        ":pd save|load [file]",
        lambda s, g, u, a, sel: cmd_pd(s, g, u, a),
    ),
    ViewCommand(
        "opt",
        "Optimization",
        "Define, run and analyse LP/MIP models",
        ":opt [def|run|sens|sweep|list|undef] ...",
        lambda s, g, u, a, sel: cmd_opt(s, g, u, a, sel=sel),
    ),
    ViewCommand(
        "goal",
        "Optimization",
        "Goal seek",
        ":goal <cell> = <target> by <cell> [in <lo>:<hi>]",
        lambda s, g, u, a, sel: cmd_goal(s, g, u, a),
    ),
    ViewCommand(
        "view",
        "View",
        "The sheet as a scrollable table",
        ":view",
        lambda s, g, u, a, sel: cmd_view(s, g),
        aliases=("v",),
    ),
    ViewCommand(
        "ask",
        "View",
        "Ask an AI agent to read or edit this workbook, in a panel",
        ":ask [message]",
        lambda s, g, u, a, sel: cmd_ask(s, g, u, a, sel),
    ),
    ViewCommand(
        "provider",
        "View",
        "Choose the agent's provider and its AI model, for later sessions too",
        ":provider [name] [model | default]",
        lambda s, g, u, a, sel: cmd_provider(s, g, u, a, sel),
    ),
    ViewCommand(
        "help",
        "Help",
        "List commands, or show one command's usage",
        ":help [command]",
        lambda s, g, u, a, sel: cmd_help(s, a),
    ),
)

VIEW_BY_NAME: dict[str, ViewCommand] = {n: c for c in VIEW_COMMANDS for n in c.names}


def cmd_help(stdscr: curses.window, args: str) -> bool:
    from .completion import help_lines

    topic = args.strip()
    lines = help_lines(topic)
    if lines is None:
        show_error(stdscr, f"no such command: {topic} (press any key)")
    else:
        pager(stdscr, f"Help: :{topic}" if topic else "Commands", lines)
    return False


def cmdexec(
    stdscr: curses.window,
    g: Grid,
    undo: UndoManager,
    text: str,
    sel: tuple[int, int, int, int] | None = None,
) -> bool:
    text = text.strip()
    if not text:
        return False

    parts = text.split(None, 1)
    cmd = parts[0].lower()
    args = parts[1] if len(parts) > 1 else ""

    # Shared commands first. `gridcalc.commands` owns the operation; this
    # layer's job is to collect the arguments a terminal collects (a prompt on
    # the status line, a range picker) and to present the result. A command
    # that needs no prompting falls straight through to `_run_shared`.
    resolved = _resolve_shared_args(stdscr, g, cmd, args, sel)
    if resolved is not _NOT_SHARED:
        if resolved is None:
            return False  # the user cancelled at a prompt
        return _run_shared(stdscr, g, undo, cmd, resolved, sel)

    view_cmd = VIEW_BY_NAME.get(cmd)
    if view_cmd is not None:
        return view_cmd.run(stdscr, g, undo, args, sel)

    stdscr.addnstr(
        curses.LINES - 1,
        0,
        f"Unknown command: {cmd}; :help lists commands (press any key)",
        curses.COLS - 1,
    )
    stdscr.clrtoeol()
    stdscr.refresh()
    stdscr.getch()
    return False
