"""The `openai` and `anthropic` packages behind the agent (`gridcalc.agent`).

Each class sends the conversation through its provider's own API and fills in a
reply. They replace the plain HTTP loop for these two because OpenAI's chat
completions refuse tools on current models, and Anthropic's version of it has
no prompt caching. The packages are optional and imported on first use.

The history keeps the provider's own output items under ``native``, since
reasoning must go back unchanged. Messages before ``dropped`` are rebuilt
without them: reasoning is refused once the messages before it have changed.
"""

from __future__ import annotations

import importlib
import json
import socket
from collections.abc import Callable
from typing import Any, Protocol

Message = dict[str, Any]


class Reply(Protocol):
    """What a client fills in; see `gridcalc.agent._Reply`."""

    usage: Any
    error: str
    finish: str
    native: list[Any]

    @property
    def shown(self) -> bool: ...
    def show(self, text: str) -> None: ...
    def call(self, id: str, name: str, arguments: str) -> None: ...


class Client:
    """One provider's package. ``package`` holds the module, for its exception types."""

    name = ""

    def __init__(
        self,
        base: str,
        key: str,
        timeout: tuple[float, float],
        on_socket: Callable[[socket.socket], None],
    ) -> None:
        """``on_socket`` gets each connection's socket, so another thread can shut it down.

        ``timeout`` is for connecting and for a read. Raises ``ImportError``
        without the package.
        """
        self.package: Any = importlib.import_module(self.name)

        def trace(event: str, info: dict[str, Any]) -> None:
            stream = info.get("return_value")
            if event.endswith((".connect_tcp.complete", ".start_tls.complete")) and stream:
                on_socket(stream.get_extra_info("socket"))

        def watch(request: Any) -> None:
            request.extensions["trace"] = trace

        connect, read = timeout
        self._client = self._connect(
            # Always given: the package would otherwise take an address from the environment,
            # and the panel would name the wrong receiver.
            base_url=base,
            api_key=key or None,
            max_retries=0,  # the agent retries, and Stop ends its wait
            timeout=self.package.Timeout(read, connect=connect),
            http_client=self.package.DefaultHttpxClient(event_hooks={"request": [watch]}),
        )

    def _connect(self, **options: Any) -> Any:
        raise NotImplementedError

    def models(self) -> list[str]:
        """The names of the provider's models."""
        with self._client:
            return [m.id for m in self._client.models.list()]

    def send(
        self,
        model: str,
        tools: list[dict[str, Any]],
        messages: list[Message],
        dropped: int,
        reply: Reply,
        check: Callable[[], None],
    ) -> None:
        """Send ``messages`` and fill in ``reply``. ``check`` raises once the user stops."""
        raise NotImplementedError


class OpenAI(Client):
    """The Responses API. Nothing is stored on OpenAI's side."""

    name = "openai"

    def _connect(self, **options: Any) -> Any:
        return self.package.OpenAI(**options)

    def send(
        self,
        model: str,
        tools: list[dict[str, Any]],
        messages: list[Message],
        dropped: int,
        reply: Reply,
        check: Callable[[], None],
    ) -> None:
        with self._client.responses.create(
            model=model,
            input=self._input(messages, dropped),
            # Not strict: that would need every argument to be required.
            tools=[{"type": "function", "strict": False, **t["function"]} for t in tools],
            store=False,
            stream=True,
        ) as stream:
            for event in stream:
                check()
                if event.type in ("response.output_text.delta", "response.refusal.delta"):
                    reply.show(event.delta)
                elif event.type == "response.output_item.added":
                    if event.item.type == "message" and reply.shown:
                        reply.show("\n\n")
                elif event.type == "error":
                    reply.error = json.dumps({"code": event.code, "message": event.message})
                elif event.type in (
                    "response.completed",
                    "response.incomplete",
                    "response.failed",
                ):
                    self._finish(event.response, reply)

    @staticmethod
    def _finish(response: Any, reply: Reply) -> None:
        if response.status == "failed":
            error = response.error
            reply.error = json.dumps(
                {"code": error and error.code, "message": error.message if error else "failed"}
            )
            return
        why = response.incomplete_details and response.incomplete_details.reason
        reply.finish = {None: "stop", "content_filter": "content_filter"}.get(why, "length")
        reply.native = list(response.output)
        for item in response.output:
            if item.type == "function_call":
                reply.call(item.call_id, item.name, item.arguments)
        if (used := response.usage) is not None:
            details = used.input_tokens_details
            reply.usage = {
                "prompt_tokens": used.input_tokens,
                "completion_tokens": used.output_tokens,
                "prompt_tokens_details": {"cached_tokens": details and details.cached_tokens},
            }

    @staticmethod
    def _input(messages: list[Message], dropped: int) -> list[Any]:
        out: list[Any] = []
        for i, m in enumerate(messages):
            if m["role"] == "system":
                # A message, since the `instructions` field is never cached.
                out.append({"role": "developer", "content": m["content"]})
            elif m["role"] == "tool":
                out.append(
                    {
                        "type": "function_call_output",
                        "call_id": m["tool_call_id"],
                        "output": m["content"],
                    }
                )
            elif i >= dropped and m.get("native"):
                out += m["native"]
            else:
                if m["content"]:
                    out.append({"role": m["role"], "content": m["content"]})
                out += [
                    {"type": "function_call", "call_id": c["id"], **c["function"]}
                    for c in m.get("tool_calls", ())
                ]
        return out


class Anthropic(Client):
    """The Messages API, with prompt caching."""

    name = "anthropic"
    MAX_TOKENS = 64_000  # required; every current Claude model allows it

    def _connect(self, **options: Any) -> Any:
        return self.package.Anthropic(**options)

    def send(
        self,
        model: str,
        tools: list[dict[str, Any]],
        messages: list[Message],
        dropped: int,
        reply: Reply,
        check: Callable[[], None],
    ) -> None:
        functions = [t["function"] for t in tools]
        with self._client.messages.stream(
            model=model,
            max_tokens=self.MAX_TOKENS,
            system=messages[0]["content"],
            messages=self._messages(messages[1:], dropped - 1),
            tools=[
                {
                    "name": f["name"],
                    "description": f["description"],
                    "input_schema": f["parameters"],
                }
                for f in functions
            ],
            cache_control={"type": "ephemeral"},
        ) as stream:
            for event in stream:
                check()
                if event.type == "text":
                    reply.show(event.text)
                elif event.type == "content_block_start":
                    if event.content_block.type == "text" and reply.shown:
                        reply.show("\n\n")
                elif event.type == "message_stop":
                    self._finish(stream.get_final_message(), reply)

    @staticmethod
    def _finish(message: Any, reply: Reply) -> None:
        reply.finish = {
            "refusal": "content_filter",
            "max_tokens": "length",
            "model_context_window_exceeded": "length",
        }.get(message.stop_reason, "stop")
        reply.native = list(message.content)
        for block in message.content:
            if block.type == "tool_use":
                reply.call(block.id, block.name, json.dumps(block.input))
        used = message.usage
        cached = used.cache_read_input_tokens or 0
        reply.usage = {
            # Anthropic counts cached tokens apart.
            "prompt_tokens": used.input_tokens + cached + (used.cache_creation_input_tokens or 0),
            "completion_tokens": used.output_tokens,
            "prompt_tokens_details": {"cached_tokens": cached},
        }

    @staticmethod
    def _messages(messages: list[Message], dropped: int) -> list[Message]:
        out: list[Message] = []
        results: list[dict[str, Any]] | None = None
        for i, m in enumerate(messages):
            if m["role"] == "tool":
                if results is None:  # one message answers all the calls of a reply
                    results = []
                    out.append({"role": "user", "content": results})
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": m["tool_call_id"],
                        "content": m["content"],
                        "is_error": m["content"].startswith("error: "),
                    }
                )
                continue
            results = None
            if i >= dropped and m.get("native"):
                out.append({"role": "assistant", "content": m["native"]})
                continue
            content = [{"type": "text", "text": m["content"]}] if m["content"] else []
            content += [
                {
                    "type": "tool_use",
                    "id": c["id"],
                    "name": c["function"]["name"],
                    "input": json.loads(c["function"]["arguments"]),
                }
                for c in m.get("tool_calls", ())
            ]
            if content:  # an empty message is refused
                out.append({"role": m["role"], "content": content})
        return out


CLIENTS: dict[str, type[Client]] = {c.name: c for c in (OpenAI, Anthropic)}
