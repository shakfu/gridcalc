"""A conversation about the open workbook, for a frontend's agent panel.

`Session` runs the agent (`gridcalc.agent`, or a program of the user's through
`gridcalc.acp`) on a worker thread and keeps the
transcript. It knows no view: a frontend polls it, and holds the host's lock
whenever it touches the workbook. The agent can edit the workbook but not save
it. Design: `docs/dev/builtin-agent.md`.
"""

from __future__ import annotations

import json
import os
import secrets
import shlex
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .acp import AcpAgent
from .agent import PROVIDERS, Agent, AgentError, Usage, model_names
from .config import AGENT_PROVIDERS, Config
from .engine import Mode, _write_atomic
from .live import Approval, Host, LiveWorkspace
from .mcptools import ToolError

MAX_SUMMARY = 100
MAX_DETAIL = 300
# The arguments that say what a call acts on, in the order shown.
_SHOWN = ("command", "args", "range", "targets", "cells", "items", "formulas", "cell", "goal")


@dataclass
class Entry:
    """One item of the transcript.

    ``kind`` is "user", "text" (the agent's), "tool" or "note". ``detail`` is
    why a failed tool call was refused.
    """

    kind: str
    text: str
    failed: bool = False
    detail: str = ""


def _choices_path() -> Path:
    state = os.environ.get("XDG_STATE_HOME")
    return (Path(state) if state else Path.home() / ".local" / "state") / "gridcalc" / "ask.json"


def _choices(config: Config) -> tuple[str, dict[str, str]]:
    """The provider and each provider's model, as last chosen in a panel.

    Empty once ``config`` names another provider or model than it did then, so
    that an edit to the config takes effect.
    """
    try:
        data = json.loads(_choices_path().read_text(encoding="utf-8"))
        if data["config"] != [config.agent_provider, config.agent_model]:
            return "", {}
        provider, models = data["provider"], data["models"]
        if provider in AGENT_PROVIDERS and all(isinstance(m, str) for m in models.values()):
            return provider, models
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass  # none yet, or damaged
    return "", {}


def _apply(config: Config, provider: str, models: dict[str, str]) -> Config:
    if provider in ("", config.agent_provider):
        return replace(config, agent_model=models.get(config.agent_provider) or config.agent_model)
    # The address in the config is for its own provider. Sending another one's
    # key there would disclose it.
    return replace(
        config, agent_provider=provider, agent_model=models.get(provider, ""), agent_url=""
    )


def chosen(config: Config) -> Config:
    """``config`` with the provider and model last chosen in a panel."""
    return _apply(config, *_choices(config))


def choose(config: Config, provider: str = "", model: str | None = None) -> Config:
    """Choose for this and later runs, and return what `chosen` now does.

    ``provider`` "" keeps the current one. ``model`` None keeps the one last
    chosen for it, and "" returns to its default. Raises OSError if the choice
    cannot be saved.
    """
    current, models = _choices(config)
    provider = provider or current or config.agent_provider
    if model is not None:
        models = {**models, provider: model}
    data = {
        "config": [config.agent_provider, config.agent_model],
        "provider": provider,
        "models": {k: v for k, v in models.items() if v},
    }
    path = _choices_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(tmp: str) -> None:
        Path(tmp).write_text(json.dumps(data, indent=1), encoding="utf-8")

    _write_atomic(str(path), write)
    return _apply(config, provider, models)


# What each provider offers, by provider and by its address or command; kept until exit.
_offered: dict[tuple[str, str], list[str]] = {}


def models(config: Config, provider: str) -> list[str]:
    """The names of ``provider``'s models. The first call waits for its server.

    Raises AgentError if they cannot be had.
    """
    if provider not in AGENT_PROVIDERS:
        raise AgentError(f"no provider {provider!r}")
    config = _apply(config, provider, {})
    if provider == "acp":
        names = _offered.get((provider, config.agent_command))
        if not names:
            raise AgentError("the agent lists its models once it has answered a message")
        return names
    key = (provider, config.agent_url)
    if key not in _offered:
        _offered[key] = model_names(provider, config.agent_url or None)
    return _offered[key]


class Session:
    """One conversation. Every method returns at once; the turn runs on its own thread."""

    def __init__(
        self,
        host: Host,
        config: Config,
        on_edit: Callable[[str, list[tuple[str, int, int]]], None] = lambda tool, cells: None,
    ) -> None:
        self.id = secrets.token_hex(4)
        self.provider = config.agent_provider
        self.chosen_model = config.agent_model  # "" is the provider's default
        self.model = config.agent_model
        if config.agent_provider == "acp":
            name = os.path.basename((config.agent_command.split() or ["the agent"])[0])
            self.model = self.model or name
            self.notice = (
                f"{name} runs on your computer with its own tools, such as a shell, and may use "
                "them without asking. Your messages and the cells it reads go to its provider."
            )
        else:
            provider = PROVIDERS[config.agent_provider]
            self.model = self.model or provider.model
            to = urlsplit(config.agent_url or provider.base).netloc
            self.notice = f"Your messages and the cells the agent reads go to {to}."
        self.entries: list[Entry] = []
        self.touched = sys.maxsize  # the first entry changed since a frontend reset this
        self._steps: dict[str, Entry] = {}  # which entry shows an outside agent's own tool call
        self._called = Entry("tool", "")  # the last gridcalc call
        self._calls = threading.Lock()
        self.usage = Usage()
        self.approval = Approval(lambda: self._halt.is_set())
        self._host = host
        self._config = config
        self._live = LiveWorkspace(host, self.approval.ask, on_edit)
        self._live.access = "edit"
        self._live.stopped = lambda: self._halt.is_set()
        self._agent: Agent | AcpAgent | None = None
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def send(self, text: str, selected: str = "") -> str:
        """Start a turn. ``selected`` is the user's selection, as ``Sheet1!A1:B3``.

        Returns why it did not start, or "".
        """
        text = text.strip()
        if not text:
            return "nothing to send"
        if self.running:
            return "the agent is still working"
        if self._live.access == "off":
            return "this conversation has ended"
        if self._host._g.mode == Mode.PYTHON:
            return "the agent cannot use a PYTHON-mode workbook: its formulas are code"
        if self._agent is None:
            try:
                self._agent = self._make_agent()
            except AgentError as exc:
                return str(exc)
        self.entries.append(Entry("user", text))
        prompt = f"[Selected: {selected[:200]}]\n\n{text}" if selected else text
        self._halt = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(self._agent, prompt, self._halt), daemon=True
        )
        self._thread.start()
        return ""

    def _make_agent(self) -> Agent | AcpAgent:
        config = self._config
        if config.agent_provider == "acp":
            try:
                command = shlex.split(config.agent_command)
            except ValueError as exc:
                raise AgentError(f"agent_command: {exc}") from exc
            if not command:
                raise AgentError("set agent_command to the program that starts the agent")
            return AcpAgent(_Offered(self), command, config.agent_model, self)
        return Agent(
            self._live,
            self.model,
            config.agent_provider,
            base=config.agent_url or None,
            on_text=self.on_text,
            on_tool=self._on_tool,
            on_result=self._on_result,
            on_wait=self._on_wait,
        )

    def stop(self) -> None:
        """End the running turn and any model it runs. Another tool finishes first."""
        self._halt.set()
        if self._agent is not None:
            self._agent.stop()

    def close(self, wait: bool = False) -> None:
        """End the conversation. ``wait``, for exit, lets a model or agent process be killed.

        Do not wait while holding the host's lock.
        """
        self._live.access = "off"  # a call already on its way must not read another workbook
        self.stop()
        if self._agent is not None:
            self._agent.close(wait)
        if wait and self._thread is not None:
            self._thread.join(2.0)

    def _run(self, agent: Agent | AcpAgent, prompt: str, halt: threading.Event) -> None:
        try:
            with self._live.turn():
                turn = agent.ask(prompt, halt)
        except Exception as exc:  # noqa: BLE001 -- the panel must say so
            self.entries.append(Entry("note", f"{type(exc).__name__}: {exc}", failed=True))
            return
        self.usage.merge(turn.usage)
        if turn.outcome == "stopped":
            self.entries.append(Entry("note", "Stopped."))
        elif turn.error:
            self.entries.append(Entry("note", turn.error, failed=True))
        elif turn.outcome == "truncated":
            self.entries.append(Entry("note", "The reply reached its length limit.", failed=True))
        elif not turn.text:
            self.entries.append(Entry("note", "The model sent no reply."))

    # --- what the agent reports, on its threads ----------------------------

    def on_text(self, text: str) -> None:
        last = self.entries[-1]
        if last.kind != "text":
            last = Entry("text", "")
            self.entries.append(last)
        last.text += text

    def _on_tool(self, name: str, args: dict[str, Any]) -> None:
        self._called = Entry("tool", _summary(name, args))
        self.entries.append(self._called)

    def _on_result(self, text: str, failed: bool) -> None:
        if failed:
            self._called.failed = True
            self._called.detail = text[:MAX_DETAIL]
            self._touch(self._called)

    def _on_wait(self, seconds: float) -> None:
        text = f"The provider is busy or limits requests. Trying again in {seconds:.0f} s."
        self.entries.append(Entry("note", text))

    def _touch(self, entry: Entry) -> None:
        """Have the entry sent again. An equal one before it does no harm."""
        self.touched = min(self.touched, self.entries.index(entry))

    def on_step(self, id: str, text: str, failed: bool, detail: str) -> None:
        """Show or update a call of one of an outside agent's own tools."""
        entry = self._steps.get(id)
        if entry is None:
            entry = self._steps[id] = Entry("tool", "")
            self.entries.append(entry)
        entry.text, entry.failed, entry.detail = _short(text), failed, detail[:MAX_DETAIL]
        self._touch(entry)

    def permit(self, title: str, text: str) -> bool:
        """Ask the user about something an outside agent wants to do."""
        note = (
            "The agent will use a tool of its own, outside gridcalc. The text below is what it "
            "says it will do. Text in the workbook may have led it to this."
        )
        return self.approval.put(title, note, text)

    def on_models(self, names: list[str]) -> None:
        _offered["acp", self._config.agent_command] = names

    def on_model(self, name: str) -> None:
        self.model = name

    def _call(self, name: str, args: dict[str, Any]) -> str:
        """A gridcalc call by an outside agent, which only a running turn may make."""
        with self._calls:
            if self._halt.is_set() or not self.running:
                raise ToolError("the user's turn is over; wait for their next message")
            self._on_tool(name, args)
            try:
                return self._live.call(name, args)
            except Exception as exc:
                self._on_result(str(exc), True)
                raise


class _Offered:
    """The workbook's tools as an outside agent gets them."""

    def __init__(self, session: Session) -> None:
        self.tools = session._live.tools
        self.instructions = session._live.instructions
        self.call = session._call


def _summary(name: str, args: dict[str, Any]) -> str:
    """A tool call in one line, as ``edit cells A1, B2``. The arguments are unchecked."""
    out = name.replace("_", " ")
    if name == "edit_sheet":
        return _short(f"{args.get('action')} sheet {args.get('sheet')} {args.get('name', '')}")
    if isinstance(steps := args.get("commands"), list):
        return _short(f"{out} " + "; ".join(_summary("", s) for s in steps if isinstance(s, dict)))
    for key in _SHOWN:
        value = args.get(key)
        if isinstance(value, (list, dict)):
            value = ", ".join(map(str, value))
        if isinstance(value, str) and value:
            out += f" {value}"
    return _short(out)


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_SUMMARY else text[: MAX_SUMMARY - 3] + "..."
