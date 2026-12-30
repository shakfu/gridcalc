"""An agent whose only tools are gridcalc's (`docs/dev/builtin-agent.md`).

`Agent` sends a conversation to a model, streamed, and runs the tools it asks for
on a `Workspace`. It speaks OpenAI chat completions itself; OpenAI and Anthropic
are reached through their own packages (`gridcalc.agentsdk`). It has no shell or file tools,
so text in a workbook can direct it only at that workspace. It has no view: a
frontend passes callbacks, and calls :meth:`Agent.stop` from another thread.

The loop follows `scripts/agent.py` of https://github.com/shakfu/myra (MIT).
"""

from __future__ import annotations

import contextlib
import http.client
import json
import logging
import math
import os
import socket
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

from . import agentsdk
from .mcptools import ToolError, Workspace

log = logging.getLogger(__name__)

MAX_TOOL_CALLS = 100  # per turn, so a looping model stops
REPEATS_TOLD = 3  # identical calls in a turn before the model is told
MAX_REPEATS = 5  # and before the turn ends
MAX_RESPONSE = 64 * 1024 * 1024
MAX_ERROR = 2_000  # characters of a server's error shown
MAX_CALL_INDEX = 255
RETRIES = 4
RETRY_DELAY_S = 1.0  # doubles each time
LIMIT_RETRIES = 6  # for a rate limit, which can last a minute: 63 s in all
MAX_WAIT_S = 120.0  # a server that asks for longer ends the turn
TOLD_S = 5.0  # a wait of this long is shown to the user
CONNECT_S = 15.0
LIST_S = 5.0  # for a list of models, which the user waits for
READ_S = 600.0  # a local model can take minutes to read a long prompt
MIN_CUT = 2_000  # characters of a tool result worth leaving out
DROPPED = "[output dropped to fit the context]"

ROLE = (
    "You are the assistant inside gridcalc, a spreadsheet program. Work through its tools: keep "
    "data, formulas and models in the workbook, and check a result before you report it. Be "
    "concise. Replies are shown as plain text, so use no Markdown."
)


@dataclass(frozen=True)
class Provider:
    """A model provider: a server of OpenAI chat completions, or one with its own package."""

    base: str
    key_env: str
    model: str  # used when the user names none
    key_optional: bool = False
    cache_control: bool = False  # Claude models cache a prompt only when asked
    max_tokens: int | None = None  # OpenRouter reserves credit for the most a reply can cost
    models: str = "/models"  # lists its models
    package: str = ""  # the Python package that reaches it, also the name of gridcalc's extra


PROVIDERS = {
    "openrouter": Provider(
        "https://openrouter.ai/api/v1",
        "OPENROUTER_API_KEY",
        "anthropic/claude-haiku-5.5",
        cache_control=True,
        max_tokens=32_000,
        models="/models?supported_parameters=tools",
    ),
    "openai": Provider(
        "https://api.openai.com/v1", "OPENAI_API_KEY", "gpt-6-luna", package="openai"
    ),
    "anthropic": Provider(
        "https://api.anthropic.com",
        "ANTHROPIC_API_KEY",
        "claude-haiku-5-5",
        key_optional=True,  # the package also finds a sign-in made with `ant auth login`
        package="anthropic",
    ),
    "local": Provider("http://localhost:8080/v1", "LOCAL_API_KEY", "default", key_optional=True),
}


@dataclass
class Usage:
    """Tokens and cost as the server reports them. ``cost`` is None if it reports none."""

    requests: int = 0
    tokens_in: int = 0
    cached: int = 0
    tokens_out: int = 0
    cost: float | None = None

    def add(self, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        self.requests += 1
        self.tokens_in += int(_num(usage, "prompt_tokens"))
        self.tokens_out += int(_num(usage, "completion_tokens"))
        self.cached += int(_num(usage.get("prompt_tokens_details"), "cached_tokens"))
        if isinstance(usage.get("cost"), (int, float)):
            self.cost = (self.cost or 0.0) + _num(usage, "cost")

    def merge(self, other: Usage) -> None:
        self.requests += other.requests
        self.tokens_in += other.tokens_in
        self.cached += other.cached
        self.tokens_out += other.tokens_out
        if other.cost is not None:
            self.cost = (self.cost or 0.0) + other.cost


@dataclass
class Turn:
    """How one user turn ended.

    ``outcome`` is "complete", "truncated" (length limit or tool-call cap),
    "stopped" or "error". ``text`` is the last reply.
    """

    outcome: str = "complete"
    text: str = ""
    error: str = ""
    usage: Usage = field(default_factory=Usage)
    calls: int = 0


class AgentError(Exception):
    """The model could not be reached or refused; the text says why."""


class _Stopped(Exception):
    pass


class _ContextFull(AgentError):
    pass


def _address(provider: str, base: str | None, key: str | None) -> tuple[str, str]:
    """The address of ``provider``'s server, checked, and the key for it."""
    p = PROVIDERS[provider]
    key = key if key is not None else os.environ.get(p.key_env, "")
    if not key and not p.key_optional:
        raise AgentError(f"{p.key_env} is not set")
    base = (base or p.base).rstrip("/")
    url = urlsplit(base)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise AgentError(f"not an http or https address: {base}")
    return base, key


def _package(
    provider: str, base: str, key: str, read_s: float, on_socket: Callable[[socket.socket], None]
) -> agentsdk.Client | None:
    """The client from ``provider``'s own package, or None if it needs none."""
    name = PROVIDERS[provider].package
    if not name:
        return None
    try:
        return agentsdk.CLIENTS[name](base, key, (min(CONNECT_S, read_s), read_s), on_socket)
    except ImportError as exc:
        raise AgentError(
            f"{provider} needs the {name} package: pip install 'gridcalc[extras]' ({exc})"
        ) from exc
    except Exception as exc:  # noqa: BLE001 -- such as a damaged sign-in file
        raise AgentError(f"{name}: {exc}"[:MAX_ERROR]) from exc


def model_names(provider: str, base: str | None = None, key: str | None = None) -> list[str]:
    """The models ``provider`` offers, sorted. Blocks for a request; raises AgentError."""
    base, key = _address(provider, base, key)
    client = _package(provider, base, key, LIST_S, lambda sock: None)
    try:
        if client is not None:
            return sorted(client.models())
        url = urlsplit(base + PROVIDERS[provider].models)
        https = url.scheme == "https"
        make = http.client.HTTPSConnection if https else http.client.HTTPConnection
        conn = make(url.hostname or "", url.port, timeout=LIST_S)
        try:
            path = f"{url.path}?{url.query}" if url.query else url.path
            conn.request("GET", path, headers={"Authorization": f"Bearer {key}"} if key else {})
            res = conn.getresponse()
            text = res.read(MAX_RESPONSE).decode("utf-8", "replace")
        finally:
            conn.close()
        if res.status != 200:
            raise _failure(f"http {res.status}", text, res.status)
        # OpenRouter also lists models for batches only, and says which.
        return sorted(
            str(m["id"])
            for m in json.loads(text)["data"]
            if any("chat/completions" in e for e in m.get("endpoints") or ["chat/completions"])
        )
    except AgentError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError):
        raise AgentError("the server's list of models cannot be read") from None
    except Exception as exc:  # noqa: BLE001 -- a network error, or any the package raises
        raise AgentError(f"{exc or type(exc).__name__}"[:MAX_ERROR]) from exc


class Agent:
    """One conversation. ``ask`` blocks, so run it off the frontend's thread."""

    def __init__(
        self,
        workspace: Workspace,
        model: str,
        provider: str = "openrouter",
        *,
        base: str | None = None,
        key: str | None = None,
        on_text: Callable[[str], None] = lambda text: None,
        on_tool: Callable[[str, dict[str, Any]], None] = lambda name, args: None,
        on_result: Callable[[str, bool], None] = lambda text, failed: None,
        on_wait: Callable[[float], None] = lambda seconds: None,
    ) -> None:
        self._provider = PROVIDERS[provider]
        self.model = model
        base, self._key = _address(provider, base, key)
        self._url = urlsplit(base + "/chat/completions")
        self._workspace = workspace
        self._on_text, self._on_tool, self._on_result = on_text, on_tool, on_result
        self._on_wait = on_wait
        self._tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["inputSchema"],
                },
            }
            for t in (tool.describe() for tool in workspace.tools.values())
        ]
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": f"{ROLE}\n\n{workspace.instructions}"}
        ]
        self._moved: dict[str, str] = {}  # revisions this reply's own edits replaced
        self._dropped = 0  # tool output before this message is left out of requests
        self._repeats: Counter[tuple[str, str]] = Counter()
        self._halt = threading.Event()
        self._sock: socket.socket | None = None
        self._client = _package(provider, base, self._key, READ_S, self._connected)

    def _connected(self, sock: socket.socket) -> None:
        """Keep the socket of a new connection, for :meth:`stop`."""
        self._sock = sock
        if self._halt.is_set():  # stopped before stop() could see it
            raise _Stopped

    def stop(self) -> None:
        """End the running turn. Safe from any thread; a running tool finishes first."""
        self._halt.set()
        if (sock := self._sock) is not None:
            with contextlib.suppress(OSError):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)  # unblocks the reader
            if sys.platform == "win32":  # only a close does there; elsewhere it can hang
                with contextlib.suppress(OSError):
                    socket.close(sock.detach())

    def close(self, wait: bool = False) -> None:
        """End the conversation. There is nothing to ``wait`` for."""
        self.stop()

    def ask(self, text: str, halt: threading.Event | None = None) -> Turn:
        """Run one user turn. Never raises for a failed request; see :class:`Turn`.

        A caller that may stop the turn before this runs passes its own ``halt``
        and sets it, besides calling :meth:`stop`.

        A turn that fails or is stopped keeps its finished tool calls in the
        history, because the workbook keeps their edits.
        """
        self._halt = halt or threading.Event()
        self._repeats.clear()
        turn = Turn()
        start = len(self.messages)
        self.messages.append({"role": "user", "content": text})
        try:
            while self._step(turn):
                pass
        except _Stopped:
            turn.outcome = "stopped"
        except AgentError as exc:
            turn.outcome, turn.error = "error", str(exc)
        if turn.outcome in ("stopped", "error") and len(self.messages) == start + 1:
            self.messages.pop()  # nothing happened
        return turn

    # --- the loop ---------------------------------------------------------

    def _step(self, turn: Turn) -> bool:
        """One request and the tools it asks for. False when the turn is over."""
        reply = self._request()
        turn.usage.add(reply.usage)
        if reply.finish == "content_filter":
            raise AgentError("the provider refused the reply (content_filter)")
        msg = reply.message()
        if reply.finish == "length":
            turn.outcome = "truncated"
            msg.pop("tool_calls", None)  # the last may be cut short
            msg.pop("native", None)
            msg["content"] = msg["content"] or ""
        turn.text = msg["content"] or turn.text
        calls = msg.get("tool_calls", [])
        parsed = [_arguments(call) for call in calls]
        self._moved.clear()
        self.messages.append(msg)
        for call, args in zip(calls, parsed, strict=True):
            turn.calls += 1
            text, failed = self._call(call["function"]["name"], args, turn.calls)
            content = f"error: {text}" if failed else text
            self.messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
        if self._halt.is_set():
            raise _Stopped
        if turn.calls >= MAX_TOOL_CALLS:
            turn.outcome = "truncated"
            turn.error = f"stopped after {MAX_TOOL_CALLS} tool calls"
            return False
        if calls and max(self._repeats.values(), default=0) >= MAX_REPEATS:
            turn.outcome = "truncated"
            turn.error = f"stopped: the model made the same call {MAX_REPEATS} times"
            return False
        return bool(calls)

    def _call(self, name: str, args: dict[str, Any] | None, count: int) -> tuple[str, bool]:
        """A tool's result, and whether it failed. Every call gets one, or the server
        refuses the history."""
        if self._halt.is_set():
            return "skipped: the user stopped the turn", True
        if count > MAX_TOOL_CALLS:
            return "skipped: the turn reached its limit of tool calls", True
        if args is None:
            return "the arguments were not a JSON object", True
        if name not in self._workspace.tools:
            return f"no tool named {name!r}", True
        base = args.get("base_revision")
        if isinstance(base, str) and base in self._moved:
            # Several edits in one reply name the same revision; only the first can be current.
            args = {**args, "base_revision": self._moved[base]}
        self._on_tool(name, args)
        try:
            text, failed = self._workspace.call(name, args), False
            if isinstance(base, str) and self._workspace.tools[name].writes:
                self._moved[base] = json.loads(text)["revision"]
        except ToolError as exc:
            text, failed = str(exc), True
        except Exception as exc:  # noqa: BLE001 -- one failed tool must not end the turn
            log.debug("%s failed", name, exc_info=True)  # stderr would write over the terminal app
            text, failed = f"{type(exc).__name__}: {exc}", True
        self._on_result(text, failed)
        if self._repeated(name, args, failed) == REPEATS_TOLD:
            text += f"\n(You have made this same call {REPEATS_TOLD} times. Do something else.)"
        return text, failed

    def _repeated(self, name: str, args: dict[str, Any], failed: bool) -> int:
        """How often this turn has made this call. An edit makes reading again useful."""
        rest = {k: v for k, v in args.items() if k != "base_revision"}
        key = name, json.dumps(rest, sort_keys=True)
        if self._workspace.tools[name].writes and not failed and key not in self._repeats:
            for old in [k for k in self._repeats if not self._workspace.tools[k[0]].writes]:
                del self._repeats[old]
        self._repeats[key] += 1
        return self._repeats[key]

    # --- requests ---------------------------------------------------------

    def _request(self) -> _Reply:
        """The model's next reply. Retries what can pass, unless text was already shown."""
        attempt = 0
        while True:
            reply = _Reply(self._on_text)
            try:
                return self._send(reply)
            except _ContextFull:
                last = len(self.messages)
                while self.messages[last - 1]["role"] == "tool":
                    last -= 1  # the next reply needs these
                if any(m["role"] == "tool" for m in self.messages[self._dropped : last]):
                    self._dropped = last
                elif not self._cut_longest(last):
                    raise
            except _Retry as exc:
                if reply.shown or attempt == (LIMIT_RETRIES if exc.limited else RETRIES):
                    raise AgentError(str(exc)) from exc
                if exc.after > MAX_WAIT_S:
                    raise AgentError(f"{exc} (try again in {exc.after:.0f} s)") from exc
                delay = max(exc.after, RETRY_DELAY_S * 2**attempt)
                if delay >= TOLD_S:
                    self._on_wait(delay)
                if self._halt.wait(delay):
                    raise _Stopped from None
                attempt += 1

    def _cut_longest(self, start: int) -> bool:
        """Replace the longest new tool result, from ``start`` on, with a request for less."""
        results = [m for m in self.messages[start:] if len(m["content"]) > MIN_CUT]
        if not results:
            return False
        longest = max(results, key=lambda m: len(m["content"]))
        text = longest["content"]
        longest["content"] = (
            f"[The call ran, but its result of {len(text)} characters does not fit your context. "
            "Ask for less at once, such as a smaller range.]"
        )
        with contextlib.suppress(ValueError, KeyError, TypeError):  # an edit's is still needed
            longest["content"] += f' {{"revision": {json.dumps(json.loads(text)["revision"])}}}'
        return True

    def _history(self) -> list[dict[str, Any]]:
        """The messages to send, with old tool output left out if the context is full."""
        messages = []
        for i, m in enumerate(self.messages):
            if i < self._dropped:
                # Signed reasoning is refused once the messages before it have changed.
                m = {k: v for k, v in m.items() if k != "reasoning_details"}
                if m["role"] == "tool":
                    m["content"] = DROPPED
            messages.append(m)
        return messages

    def _body(self) -> bytes:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": self._history(),
            "tools": self._tools,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if self._provider.max_tokens:
            body["max_tokens"] = self._provider.max_tokens
        if self._provider.cache_control:
            body["cache_control"] = {"type": "ephemeral"}
        return json.dumps(body).encode()

    def _send(self, reply: _Reply) -> _Reply:
        """POST the conversation and read the streamed reply."""
        if self._client is not None:
            self._send_by_package(self._client, reply)
            return self._ended(reply)
        url = self._url
        https = url.scheme == "https"
        make = http.client.HTTPSConnection if https else http.client.HTTPConnection
        conn = make(url.hostname or "", url.port, timeout=CONNECT_S)
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        try:
            try:
                conn.connect()
            except ConnectionRefusedError:
                raise AgentError(f"no server answers at {url.scheme}://{url.netloc}") from None
            conn.sock.settimeout(READ_S)
            self._sock = conn.sock
            if self._halt.is_set():  # stopped before stop() could see the socket
                raise _Stopped
            conn.request("POST", url.path, self._body(), headers)
            res = conn.getresponse()
            if res.status != 200:
                text = res.read(MAX_RESPONSE).decode("utf-8", "replace")
                raise _failure(f"http {res.status}", text, res.status, res.getheader("Retry-After"))
            size = 0
            while line := res.readline(MAX_RESPONSE + 1 - size):
                size += len(line)
                if size > MAX_RESPONSE:
                    raise AgentError("the reply is too large")
                if self._halt.is_set():
                    raise _Stopped
                reply.feed(line)
        except (OSError, http.client.HTTPException) as exc:
            if self._halt.is_set():
                raise _Stopped from None
            raise _Retry(f"network error: {exc or type(exc).__name__}") from exc
        finally:
            self._sock = None
            conn.close()
        return self._ended(reply)

    def _send_by_package(self, client: agentsdk.Client, reply: _Reply) -> None:
        def check() -> None:
            if self._halt.is_set():
                raise _Stopped

        api = client.package
        check()
        try:
            client.send(self.model, self._tools, self._history(), self._dropped, reply, check)
        except _Stopped:
            raise
        except Exception as exc:  # noqa: BLE001 -- the packages also let others through
            if self._halt.is_set():
                raise _Stopped from None
            body = getattr(exc, "body", None)
            text = json.dumps(body) if isinstance(body, dict) else str(exc)
            if isinstance(exc, api.APIStatusError) and exc.status_code != 200:
                after = exc.response.headers.get("retry-after")
                raise _failure(f"http {exc.status_code}", text, exc.status_code, after) from exc
            if isinstance(exc, api.APIConnectionError):
                raise _Retry(f"network error: {exc.__cause__ or exc}") from exc
            if isinstance(exc, api.APIError):  # reported inside the stream
                raise _failure("the server reported an error", text, None) from exc
            if isinstance(exc, TypeError) and "authentication" in text:
                raise AgentError(
                    f"{self._provider.key_env} is not set, and there is no `ant auth login` sign-in"
                ) from exc
            if isinstance(exc, ValueError):
                raise _Retry(f"the reply could not be read: {exc}") from exc
            raise AgentError(f"{type(exc).__name__}: {exc}"[:MAX_ERROR]) from exc

    def _ended(self, reply: _Reply) -> _Reply:
        """``reply``, or why it is not one."""
        if self._halt.is_set():
            raise _Stopped
        if reply.error:
            raise _failure("the server reported an error", reply.error, None)
        if not (reply.finish or reply.done):
            raise _Retry("the reply ended early")
        return reply


class _Retry(Exception):
    """A failure that may pass. ``after`` is how long the server asks to wait, in seconds."""

    def __init__(self, text: str, after: float = 0.0, limited: bool = False) -> None:
        super().__init__(text)
        self.after = after
        self.limited = limited


def _seconds(value: str | None) -> float:
    """The seconds a ``Retry-After`` header asks for, given as a number or a date; else 0."""
    if not value:
        return 0.0
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, OverflowError):
            return 0.0
    return max(0.0, seconds) if math.isfinite(seconds) else 0.0


def _failure(what: str, body: str, status: int | None, retry_after: str | None = None) -> Exception:
    """The exception for a server's error, from its status, body and ``Retry-After``."""
    error: Any = None
    with contextlib.suppress(ValueError):
        error = json.loads(body)
    if isinstance(error, dict) and isinstance(error.get("error"), dict):
        error = error["error"]
    error = error if isinstance(error, dict) else {}
    message = error.get("message")
    text = message if isinstance(message, str) else body.strip()
    meta = error.get("metadata")
    if isinstance(meta, dict) and isinstance(meta.get("raw"), str):
        text += f" ({meta['raw']})"  # OpenRouter's message says only that the provider failed
    text = f"{what}: {text}"[:MAX_ERROR]
    if status in (None, 400, 413) and _too_long(error, body):
        return _ContextFull(f"the conversation no longer fits the model's context ({text})")
    if "insufficient_quota" in (error.get("code"), error.get("type")):
        return AgentError(text)  # OpenAI's 429 for an empty account, which waiting does not fill
    limited = 429 in (status, error.get("code"))
    if status is None or limited or status >= 500:
        return _Retry(text, _seconds(retry_after), limited)
    return AgentError(text)


def _too_long(error: dict[str, Any], body: str) -> bool:
    """OpenAI's code and llama-server's type, then wording, which varies by server."""
    if (
        error.get("code") == "context_length_exceeded"
        or error.get("type") == "exceed_context_size_error"
    ):
        return True
    low = body.lower()
    return any(
        s in low
        for s in (
            "context size",
            "context length",
            "context window",
            "maximum context",
            "prompt is too long",
            "too many tokens",
        )
    )


class _Reply:
    """A streamed reply. The server is not trusted, so each field is type-checked."""

    def __init__(self, on_text: Callable[[str], None]) -> None:
        self._on_text = on_text
        self._content: list[str] = []
        self._extra: dict[str, list[str]] = {}  # reasoning, refusal
        self._calls: dict[int, dict[str, Any]] = {}
        self._args: dict[int, list[str]] = {}
        self._details: list[dict[str, Any]] = []
        self.usage: Any = None
        self.error = ""
        self.finish = ""
        self.native: list[Any] = []  # the provider's own items, when its package was used
        self.done = False

    @property
    def shown(self) -> bool:
        return bool(self._content)

    def show(self, text: str) -> None:
        self._content.append(text)
        self._on_text(text)

    def call(self, id: str, name: str, arguments: str) -> None:
        """Add a complete tool call."""
        i = len(self._calls)
        self._calls[i] = {"id": id, "type": "function", "function": {"name": name}}
        self._args[i] = [arguments]

    def feed(self, line: bytes) -> None:
        """One line of the event stream."""
        if not line.startswith(b"data:"):
            return
        data = line[5:].strip()
        if data == b"[DONE]":
            self.done = True
            return
        try:
            chunk = json.loads(data)
        except ValueError:
            return
        if not isinstance(chunk, dict):
            return
        if chunk.get("error"):
            self.error = json.dumps(chunk["error"])
        if isinstance(chunk.get("usage"), dict):
            self.usage = chunk["usage"]
        choices = chunk.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else None
        if not isinstance(choice, dict):
            return
        if isinstance(choice.get("finish_reason"), str):
            self.finish = choice["finish_reason"]
        delta = choice.get("delta")
        for key, value in delta.items() if isinstance(delta, dict) else ():
            if key == "content" and isinstance(value, str) and value:
                self.show(value)
            elif key == "tool_calls" and isinstance(value, list):
                self._merge_calls(value)
            elif key == "reasoning_details" and isinstance(value, list):
                self._merge_details(value)
            elif isinstance(value, str) and value and key != "role":
                self._extra.setdefault(key, []).append(value)

    def _merge_calls(self, deltas: list[Any]) -> None:
        """Calls arrive in pieces keyed by index: arguments are joined, the rest is set."""
        for d in deltas:
            if not isinstance(d, dict) or not 0 <= (at := _num(d, "index")) <= MAX_CALL_INDEX:
                continue
            i = int(at)
            call = self._calls.setdefault(
                i, {"id": f"call_{i}", "type": "function", "function": {"name": ""}}
            )
            fn = d.get("function")
            fn = fn if isinstance(fn, dict) else {}
            if isinstance(d.get("id"), str) and d["id"]:
                call["id"] = d["id"]
            if isinstance(fn.get("name"), str) and fn["name"]:
                call["function"]["name"] = fn["name"]
            if isinstance(fn.get("arguments"), str):
                self._args.setdefault(i, []).append(fn["arguments"])

    def _merge_details(self, deltas: list[Any]) -> None:
        """Reasoning pieces, joined by index. They go back to the server unchanged."""
        for d in deltas:
            if not isinstance(d, dict):
                continue
            into = next(
                (
                    e
                    for e in reversed(self._details)
                    if "index" in d and e.get("index") == d["index"]
                ),
                None,
            )
            if into is None:
                self._details.append(d)
                continue
            for k, v in d.items():
                old = into.get(k)
                joined = isinstance(v, str) and isinstance(old, str) and k in ("text", "summary")
                into[k] = old + v if joined else (old if v is None else v)

    def message(self) -> dict[str, Any]:
        """The reply as a message for the history."""
        content = "".join(self._content)
        msg: dict[str, Any] = {
            "role": "assistant",
            "content": content or (None if self._calls else ""),
            **{k: "".join(v) for k, v in self._extra.items()},
        }
        if self.native:
            msg["native"] = self.native
        if self._details:
            msg["reasoning_details"] = self._details
        for i, call in self._calls.items():
            call["function"]["arguments"] = "".join(self._args.get(i, []))
        if self._calls:
            msg["tool_calls"] = [self._calls[i] for i in sorted(self._calls)]
        return msg


def _arguments(call: dict[str, Any]) -> dict[str, Any] | None:
    """A call's arguments, or None if they are not a JSON object.

    Bad ones become ``{}`` in the history, which some servers would refuse.
    """
    fn = call["function"]
    try:
        args = json.loads(fn["arguments"] or "{}")
    except (ValueError, RecursionError):
        args = None
    if not isinstance(args, dict):
        fn["arguments"] = "{}"
        return None
    fn["arguments"] = fn["arguments"] or "{}"
    return args


def _num(obj: Any, key: str) -> float:
    """``obj[key]`` if it is a number, else 0."""
    v = obj.get(key) if isinstance(obj, dict) else None
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0
