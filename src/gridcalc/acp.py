"""The agent panel's `acp` provider: an agent the user already has, such as Claude Code.

gridcalc is the client of the Agent Client Protocol, version 1
(https://agentclientprotocol.com): newline-delimited JSON-RPC over the agent's
stdin and stdout. The agent gets gridcalc's tools as an MCP server, a
`gridcalc-mcp --app` that reaches this conversation alone through its own
socket. It gets no file or terminal access from gridcalc, but it has its own,
which gridcalc cannot limit: it sees only what the agent chooses to ask about.
"""

from __future__ import annotations

import collections
import contextlib
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any, Protocol, cast

from . import __version__
from .agent import MAX_ERROR, MAX_RESPONSE, ROLE, AgentError, Turn, _num, _Stopped
from .live import Share, Tools

PROTOCOL = 1
SERVER = "gridcalc-ask"  # unlike the names in the guide, which the user's agent may have too
STOP_S = 5.0  # for the agent to end a stopped turn, before it is killed
EXIT_S = 2.0  # for it to exit by itself
MAX_SHOWN = 20_000  # characters of a request shown to the user
AUTH_REQUIRED = -32000
METHOD_NOT_FOUND = -32601

INSTRUCTIONS = (
    f"{ROLE} The tools of the MCP server {SERVER} act on the workbook the user has open; other "
    "gridcalc tools you may have do not. "
)


class View(Protocol):
    """Where the conversation shows; see `gridcalc.ask.Session`."""

    def on_text(self, text: str) -> None: ...
    def on_step(self, id: str, text: str, failed: bool, detail: str) -> None: ...
    def permit(self, title: str, text: str) -> bool | None: ...
    def on_model(self, name: str) -> None: ...
    def on_models(self, names: list[str]) -> None: ...


class _Connection:
    """The agent's process, and JSON-RPC with it."""

    def __init__(
        self,
        command: list[str],
        cwd: Path,
        on_request: Callable[[str, dict[str, Any]], dict[str, Any] | None],
        on_notice: Callable[[str, dict[str, Any]], None],
    ) -> None:
        """``on_request`` returns None for a method that is not offered."""
        self._on_request, self._on_notice = on_request, on_notice
        self._waiting: dict[int, queue.SimpleQueue[dict[str, Any] | None]] = {}
        self._next = 0
        self._write = threading.Lock()
        self._errors: collections.deque[str] = collections.deque(maxlen=5)
        self.ended = False
        try:
            self._proc = subprocess.Popen(
                command,
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,  # Ctrl-C is for gridcalc; and a kill covers its children
            )
        except OSError as exc:
            raise AgentError(f"cannot start {command[0]}: {exc.strerror or exc}") from exc
        # Popen with PIPE sets all three; the casts only tell the type checker.
        self._in, self._out, self._err = (
            cast("IO[bytes]", p) for p in (self._proc.stdin, self._proc.stdout, self._proc.stderr)
        )
        threading.Thread(target=self._read_errors, daemon=True).start()
        threading.Thread(target=self._read, daemon=True).start()

    def call(self, method: str, params: dict[str, Any]) -> tuple[int, queue.SimpleQueue[Any]]:
        """Send a request. Its reply arrives in the queue, or None if the agent ends."""
        answer: queue.SimpleQueue[Any] = queue.SimpleQueue()
        with self._write:
            self._next += 1
            me = self._next
            self._waiting[me] = answer
        if self.ended or not self._send({"id": me, "method": method, "params": params}):
            answer.put(None)
        return me, answer

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"method": method, "params": params})

    def _send(self, message: dict[str, Any]) -> bool:
        line = json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n"
        try:
            with self._write:
                self._in.write(line)
                self._in.flush()
        except (OSError, ValueError):  # it has exited, or `close` was called
            return False
        return True

    def _read(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            while line := self._out.readline(MAX_RESPONSE):
                try:
                    message = json.loads(line)
                except (ValueError, RecursionError):
                    continue  # such as a program's greeting
                if isinstance(message, dict):
                    self._take(message)
        self.ended = True
        for answer in list(self._waiting.values()):
            answer.put(None)

    def _take(self, message: dict[str, Any]) -> None:
        method, rid = message.get("method"), message.get("id")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        if not isinstance(method, str):
            answer = self._waiting.pop(rid, None) if isinstance(rid, int) else None
            if answer is not None:
                answer.put(message)
        elif rid is None:
            self._on_notice(method, params)
        else:  # apart, since the user may take time to answer
            threading.Thread(target=self._answer, args=(rid, method, params), daemon=True).start()

    def _answer(self, rid: Any, method: str, params: dict[str, Any]) -> None:
        result = self._on_request(method, params)
        if result is None:
            error = {"code": METHOD_NOT_FOUND, "message": f"not offered: {method}"}
            self._send({"id": rid, "error": error})
        else:
            self._send({"id": rid, "result": result})

    def _read_errors(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            while line := self._err.readline(10_000):
                if text := line.decode("utf-8", "replace").strip():
                    self._errors.append(text)

    def why(self) -> str:
        """Why the agent ended, as far as it said."""
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._proc.wait(1.0)
        time.sleep(0.05)  # for the last of its errors
        said = " ".join(self._errors)
        return f"the agent ended (exit {self._proc.poll()}){': ' if said else ''}{said}"[:MAX_ERROR]

    def close(self, wait: bool) -> None:
        """End the agent and all it started. Returns at once unless ``wait``."""
        self.ended = True
        self._signal(signal.SIGTERM)
        thread = threading.Thread(target=self._reap, daemon=True)
        thread.start()
        if wait:
            thread.join(EXIT_S + 1.0)

    def _reap(self) -> None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._proc.wait(EXIT_S)
        self._signal(signal.SIGKILL)  # also children that outlived it
        self._proc.wait()
        for pipe in (self._in, self._out, self._err):
            with contextlib.suppress(OSError, ValueError):
                pipe.close()

    def _signal(self, number: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self._proc.pid, number)


class AcpAgent:
    """One conversation. ``ask`` blocks, so run it off the frontend's thread."""

    def __init__(self, tools: Tools, command: list[str], model: str, view: View) -> None:
        """``tools`` answers the agent's gridcalc calls. ``model`` is "" for the agent's own."""
        if sys.platform == "win32":
            raise AgentError("the acp provider is not available on Windows yet")
        self._tools = tools
        self._command = command
        self._model = model
        self._view = view
        self._halt = threading.Event()
        self._conn: _Connection | None = None
        self._share: Share | None = None
        self._where: Path | None = None
        self._session = ""
        self._preface = ""  # instructions still to be sent
        self._steps: dict[str, dict[str, Any]] = {}  # the agent's tool calls in this turn
        self._names = frozenset(
            f"{prefix}{name}"
            for name in tools.tools
            for prefix in (f"mcp__{SERVER}__", f"{SERVER}_")
        )
        self._cost = 0.0  # as last reported; it covers the whole conversation
        self._turn: Turn | None = None
        self._closed = False
        self._life = threading.RLock()  # held to start or end the process

    def stop(self) -> None:
        """End the running turn. Safe from any thread."""
        self._halt.set()

    def close(self, wait: bool = False) -> None:
        """End the agent's process. ``wait`` for it to exit."""
        self._closed = True
        self.stop()
        self._end(wait)

    def ask(self, text: str, halt: threading.Event | None = None) -> Turn:
        """Run one user turn, starting the agent if it is not running."""
        self._halt = halt or threading.Event()
        self._turn = turn = Turn()
        self._steps.clear()
        try:
            if self._conn is None or self._conn.ended:
                self._start()
            prompt = f"{self._preface}\n\n{text}" if self._preface else text
            result = self._call(
                "session/prompt",
                {"sessionId": self._session, "prompt": [{"type": "text", "text": prompt}]},
            )
            self._preface = ""
            self._finish(turn, result.get("stopReason"))
        except _Stopped:
            turn.outcome = "stopped"
        except AgentError as exc:
            turn.outcome, turn.error = "error", str(exc)
        finally:
            self._turn = None
        return turn

    @staticmethod
    def _finish(turn: Turn, reason: Any) -> None:
        if reason == "cancelled":
            turn.outcome = "stopped"
        elif reason == "refusal":
            turn.outcome, turn.error = "error", "the agent refused to go on"
        elif reason == "max_tokens":
            turn.outcome = "truncated"
        elif reason == "max_turn_requests":
            turn.outcome, turn.error = "truncated", "the agent reached its limit of requests"

    # --- starting and ending ----------------------------------------------

    def _start(self) -> None:
        """Run the agent and open a session that has gridcalc's tools."""
        with self._life:
            self._end(False)
            if self._closed:
                raise _Stopped
            self._where = Path(tempfile.mkdtemp(prefix="gridcalc-"))
            work = self._where / "work"  # empty, so the agent's file tools start with nothing
            work.mkdir()
            try:
                self._share = Share(self._tools, self._where)
            except OSError as exc:
                raise AgentError(f"cannot offer the workbook to the agent: {exc}") from exc
            self._conn = _Connection(self._command, work, self._requested, self._noticed)
        about = self._call(
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "clientCapabilities": {},
                "clientInfo": {"name": "gridcalc", "title": "gridcalc", "version": __version__},
            },
        )
        if about.get("protocolVersion") != PROTOCOL:
            self._end(False)
            raise AgentError(f"the agent does not speak version {PROTOCOL} of the protocol")
        instructions = INSTRUCTIONS + self._tools.instructions
        params: dict[str, Any] = {
            "cwd": str(work),
            "mcpServers": [
                {
                    "name": SERVER,
                    "command": sys.executable,
                    "args": ["-m", "gridcalc.mcp", "--app"],
                    "env": [{"name": "GRIDCALC_LIVE_DIR", "value": str(self._where)}],
                }
            ],
        }
        if _get(about, "agentCapabilities", "sessionCapabilities", "systemPrompt") is not None:
            content = [{"type": "text", "text": instructions}]
            params["systemPrompt"] = {"mode": "append", "content": content}
            self._preface = ""
        else:
            self._preface = f"[{instructions}]"
        session = self._call("session/new", params)
        self._session = str(session.get("sessionId"))
        self._cost = 0.0
        self._choose_model(session)

    def _choose_model(self, session: dict[str, Any]) -> None:
        options = session.get("configOptions")
        option = next(
            (
                o
                for o in (options if isinstance(options, list) else ())
                if isinstance(o, dict) and o.get("category") == "model"
            ),
            None,
        )
        values = _values(option.get("options")) if option else []
        self._view.on_models(values)
        if self._model:
            if option is None or self._model not in values:
                self._end(False)
                known = f"; it offers {', '.join(values)}" if values else ""
                raise AgentError(f"the agent has no model {self._model!r}{known}"[:MAX_ERROR])
            self._call(
                "session/set_config_option",
                {"sessionId": self._session, "configId": option["id"], "value": self._model},
            )
            self._view.on_model(self._model)
        elif option and isinstance(option.get("currentValue"), str):
            self._view.on_model(option["currentValue"])

    def _end(self, wait: bool) -> None:
        with self._life:
            if self._share is not None:
                self._share.close()
            if self._conn is not None:
                self._conn.close(wait)
            if self._where is not None and not any((self._where / "work").iterdir()):
                shutil.rmtree(self._where, ignore_errors=True)  # files the agent made are kept
            self._share = self._conn = self._where = None

    # --- requests ---------------------------------------------------------

    def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """The result of a request. Raises once the user stops.

        A prompt is cancelled as the protocol asks. Any other request ends the
        agent, since setting it up again is all that is lost.
        """
        conn = self._conn
        if conn is None:
            raise _Stopped
        _, answer = conn.call(method, params)
        deadline = 0.0
        while True:
            try:
                reply = answer.get(timeout=0.05)
                break
            except queue.Empty:
                if not self._halt.is_set():
                    continue
                if method == "session/prompt" and not deadline:
                    conn.notify("session/cancel", {"sessionId": self._session})
                    deadline = time.monotonic() + STOP_S
                elif time.monotonic() > deadline:
                    self._end(False)
                    raise _Stopped from None
        if self._halt.is_set():
            raise _Stopped
        if reply is None:
            why = conn.why()
            self._end(False)
            raise AgentError(why)
        if "error" in reply:
            raise AgentError(self._refused(method, reply["error"]))
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    def _refused(self, method: str, error: Any) -> str:
        text = str(error.get("message") if isinstance(error, dict) else error)
        details = _get(error, "data", "details") or _get(error, "data", "message")
        if isinstance(details, str) and details not in text:
            text += f" ({details})"
        if method != "session/prompt":
            self._end(False)  # so the next message starts it again
        if _get(error, "code") == AUTH_REQUIRED:
            return f"sign in to the agent in a terminal first, then try again ({text})"[:MAX_ERROR]
        return f"the agent reported an error: {text}"[:MAX_ERROR]

    # --- what the agent sends ---------------------------------------------

    def _noticed(self, method: str, params: dict[str, Any]) -> None:
        update, turn = params.get("update"), self._turn
        if method != "session/update" or not isinstance(update, dict) or turn is None:
            return
        if params.get("sessionId") != self._session:
            return
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            text = _get(update, "content", "text")
            if isinstance(text, str) and text:
                turn.text += text
                self._view.on_text(text)
        elif kind in ("tool_call", "tool_call_update"):
            self._stepped(update)
        elif kind == "usage_update" and _get(update, "cost", "currency") == "USD":
            total = _num(update["cost"], "amount")
            turn.usage.cost = (turn.usage.cost or 0.0) + max(0.0, total - self._cost)
            self._cost = total

    def _stepped(self, update: dict[str, Any]) -> dict[str, Any]:
        """Merge an update into its tool call, and show the call unless it is gridcalc's own."""
        id = str(update.get("toolCallId"))
        step = self._steps.setdefault(id, {})
        step.update({k: v for k, v in update.items() if v is not None})
        # gridcalc shows its own calls, unless the step also did something else.
        if step.get("name") not in self._names and not _wraps_ours(step):
            failed = step.get("status") == "failed"
            self._view.on_step(id, _title(step), failed, _output(step) if failed else "")
        return step

    def _requested(self, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        if method != "session/request_permission":
            return None
        cancelled = {"outcome": {"outcome": "cancelled"}}
        call, options = params.get("toolCall"), params.get("options")
        if self._turn is None or params.get("sessionId") != self._session:
            return cancelled
        if not isinstance(call, dict) or not isinstance(options, list):
            return cancelled
        ids = {o.get("kind"): o.get("optionId") for o in options if isinstance(o, dict)}
        step = self._stepped(call)
        if step.get("name") in self._names:
            allow: bool | None = True  # these tools ask for themselves
        elif "allow_once" not in ids:
            allow = False  # nothing the user could allow for this one time
        else:
            allow = self._view.permit("Let the agent do this?", _described(step))
        choice = ids.get("allow_once") or ids.get("allow_always") if allow else None
        if allow is False:
            choice = ids.get("reject_once")
        if choice is None or self._halt.is_set():
            return cancelled
        return {"outcome": {"outcome": "selected", "optionId": choice}}


def _get(obj: Any, *keys: str) -> Any:
    """``obj[key]...``, or None where a key is missing."""
    for key in keys:
        obj = obj.get(key) if isinstance(obj, dict) else None
    return obj


def _wraps_ours(step: dict[str, Any]) -> bool:
    """Whether this is opencode's `execute`, code that calls tools, with only gridcalc's in it.

    Once it ends, opencode lists the calls it made; until then its code is all there is.
    """
    if step.get("name") != "execute":
        return False
    code = _get(step, "rawInput", "code")
    if not isinstance(code, str):
        return step.get("status") == "pending"  # the code follows
    if step.get("status") in ("completed", "failed"):
        meta = _get(step, "rawOutput", "metadata")
        calls = _get(meta, "toolCalls")
        return (
            step["status"] == "completed"
            and not _get(meta, "error")
            and isinstance(calls, list)
            and bool(calls)
            and all(str(_get(c, "tool")).startswith(f"{SERVER}.") for c in calls)
        )
    rest = re.sub(rf"""\btools\[(["']){SERVER}\1\]""", "", code)
    return rest != code and re.search(r"\btools\b", rest) is None


def _values(options: Any) -> list[str]:
    """The values of a select option, whose choices may be in groups."""
    out: list[str] = []
    for o in options if isinstance(options, list) else ():
        if isinstance(_get(o, "value"), str):
            out.append(o["value"])
        else:
            out += _values(_get(o, "options"))
    return out


def _title(step: dict[str, Any]) -> str:
    """One line for the transcript: the agent's title, and what it acts on."""
    title = str(step.get("title") or step.get("name") or "tool")
    given = step.get("rawInput")
    for key in ("command", "code", "path", "file_path", "url", "query"):
        value = _get(given, key)
        if isinstance(value, str) and value and value not in title:
            return f"{title} {value}"
    return title


def _output(step: dict[str, Any]) -> str:
    content = step.get("content")
    parts = [_get(c, "content", "text") for c in (content if isinstance(content, list) else ())]
    return " ".join(p for p in parts if isinstance(p, str))


def _described(step: dict[str, Any]) -> str:
    """All a permission request says, for the user to judge. The agent wrote it."""
    lines = [str(step.get("title") or step.get("name") or "a tool")]
    lines += [f"{key}: {step[key]}" for key in ("name", "kind") if step.get(key)]
    places = step.get("locations")
    lines += [f"path: {p['path']}" for p in places or () if _get(p, "path")]
    given = step.get("rawInput")
    for key, value in given.items() if isinstance(given, dict) else ():
        shown = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        # Indented, so a value cannot pass for another line of this list.
        lines.append(f"{key}: " + shown.replace("\n", "\n    "))
    for c in step["content"] if isinstance(step.get("content"), list) else ():
        if _get(c, "type") == "diff":
            lines += ["", f"write {c.get('path')}:", str(c.get("newText"))]
        elif isinstance(text := _get(c, "content", "text"), str):
            lines += ["", text]
    text = visible("\n".join(lines))
    return text if len(text) <= MAX_SHOWN else f"{text[:MAX_SHOWN]}\n[cut: {len(text)} characters]"


def visible(text: str) -> str:
    """``text`` with characters that do not show, or that reorder it, written as escapes."""
    return "".join(c if c.isprintable() or c in "\n\t" else f"<U+{ord(c):04X}>" for c in text)
