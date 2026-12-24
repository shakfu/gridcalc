"""`gridcalc-mcp`: gridcalc's engine as a Model Context Protocol server on stdio.

    claude mcp add gridcalc -- gridcalc-mcp --write

Newline-delimited JSON-RPC, written against the standard library: the core has
no runtime dependencies, and a server that only offers tools needs few methods.
It serves protocol 2026-07-28, where each request states its version, and the
earlier versions that open with `initialize`. The tools are in `mcptools.py`.

Requests run one at a time, so a cancellation is read only after the request it
names has finished, and has no effect.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, BinaryIO

from . import __version__
from .live import Relay
from .mcptools import ToolError, Workspace

MODERN = ("2026-07-28",)
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
UNSUPPORTED_VERSION = -32022

_META = "io.modelcontextprotocol/"
_CACHE = {"ttlMs": 3_600_000, "cacheScope": "private"}  # fixed for the server's lifetime


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class Server:
    """Answers JSON-RPC messages over a :class:`Workspace`, or over the desktop app's."""

    def __init__(self, workspace: Workspace | Relay) -> None:
        self.workspace = workspace
        self._legacy = False  # an `initialize` was answered

    def handle(self, line: bytes | str) -> str | None:
        """The reply to one line, or None when it needs none."""
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError) as exc:
            return _dump(_error(None, PARSE_ERROR, f"not JSON: {exc}"))
        if isinstance(msg, list) and msg:  # 2025-03-26 allows batches
            replies = [r for m in msg if (r := self._reply(m)) is not None]
            return _dump(replies) if replies else None
        reply = self._reply(msg)
        return None if reply is None else _dump(reply)

    def _reply(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
            return _error(None, INVALID_REQUEST, "not a JSON-RPC request")
        if "id" not in msg:
            return None  # a notification
        rid = msg["id"]
        if isinstance(rid, bool) or not isinstance(rid, (str, int)):
            return _error(None, INVALID_REQUEST, "id must be a string or an integer")
        try:
            params = msg.get("params", {})
            if not isinstance(params, dict):
                raise RpcError(INVALID_PARAMS, "params must be an object")
            return {"jsonrpc": "2.0", "id": rid, "result": self._dispatch(msg["method"], params)}
        except RpcError as exc:
            return _error(rid, exc.code, str(exc), exc.data)
        except Exception as exc:  # noqa: BLE001 -- one bad request must not end the server
            traceback.print_exc(file=sys.stderr)
            return _error(rid, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            return self._initialize(params)
        if method == "ping":
            return {}
        modern = self._modern(params)
        if not modern and (method == "server/discover" or not self._legacy):
            raise RpcError(
                INVALID_PARAMS,
                f"_meta needs {_META}protocolVersion (supported: {', '.join(MODERN)}), "
                "or call initialize first",
            )
        if method == "server/discover":
            result: dict[str, Any] = {
                "supportedVersions": [*MODERN, *LEGACY],
                "capabilities": {"tools": {}},
                "instructions": self.workspace.instructions,
                **_CACHE,
            }
        elif method == "tools/list":
            result = {"tools": [t.describe() for t in self.workspace.tools.values()]}
            if modern:
                result.update(_CACHE)
        elif method == "tools/call":
            result = self._call(params)
        else:
            raise RpcError(METHOD_NOT_FOUND, f"unknown method: {method}")
        if modern:
            result["resultType"] = "complete"
            result["_meta"] = {f"{_META}serverInfo": _info()}
        return result

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        asked = params.get("protocolVersion")
        self._legacy = True
        return {
            "protocolVersion": asked if asked in LEGACY else LEGACY[0],
            "capabilities": {"tools": {}},
            "serverInfo": _info(),
            "instructions": self.workspace.instructions,
        }

    @staticmethod
    def _modern(params: dict[str, Any]) -> bool:
        """Whether the request states a version itself. Raises if it is one not served that way."""
        meta = params.get("_meta")
        if not isinstance(meta, dict) or f"{_META}protocolVersion" not in meta:
            return False
        version = meta[f"{_META}protocolVersion"]
        if version not in MODERN:
            raise RpcError(
                UNSUPPORTED_VERSION,
                "Unsupported protocol version",
                {"supported": [*MODERN, *LEGACY], "requested": version},
            )
        if not isinstance(meta.get(f"{_META}clientCapabilities"), dict):
            raise RpcError(INVALID_PARAMS, f"_meta needs {_META}clientCapabilities")
        return True

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        name, args = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or name not in self.workspace.tools:
            raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}")
        if not isinstance(args, dict):
            raise RpcError(INVALID_PARAMS, "arguments must be an object")
        try:
            text, failed = self.workspace.call(name, args), False
        except ToolError as exc:
            text, failed = str(exc), True
        return {"content": [{"type": "text", "text": text}], "isError": failed}


def _info() -> dict[str, str]:
    return {"name": "gridcalc", "version": __version__}


def _error(rid: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    out: dict[str, Any] = {"jsonrpc": "2.0"}
    if rid is not None:
        out["id"] = rid
    out["error"] = {"code": code, "message": message}
    if data is not None:
        out["error"]["data"] = data
    return out


def _dump(msg: Any) -> str:
    return json.dumps(msg, allow_nan=False)  # ASCII, and no newline inside


def serve(server: Server, inp: BinaryIO, out: BinaryIO) -> None:
    """Answer each line of ``inp`` until it closes."""
    for line in inp:
        if not line.strip():
            continue
        reply = server.handle(line)
        if reply is not None:
            out.write(reply.encode() + b"\n")
            out.flush()


def _take_stdio() -> tuple[BinaryIO, BinaryIO]:
    """Keep stdin and stdout for the protocol.

    Descriptor 1 becomes stderr and 0 the null device, so a solver's C++ output
    or a child process cannot write into the stream or read from it.
    """
    inp, out = os.dup(0), os.dup(1)
    os.dup2(2, 1)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    return os.fdopen(inp, "rb"), os.fdopen(out, "wb")


def cli_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gridcalc-mcp",
        description="Serve workbooks to an AI agent over the Model Context Protocol (stdio).",
    )
    p.add_argument(
        "--root",
        metavar="DIR",
        help="the only directory the agent may use (default: the current one)",
    )
    p.add_argument("--write", action="store_true", help="let the agent edit and create workbooks")
    p.add_argument(
        "--trust",
        action="store_true",
        help="run the Python and the solver models of any workbook the agent opens",
    )
    p.add_argument(
        "--models",
        action="store_true",
        help="run sheet models, in their sandboxed process, but no other workbook Python",
    )
    p.add_argument(
        "--app",
        action="store_true",
        help="use the workbook open in gridcalc-web instead of files; the app sets the limits",
    )
    p.add_argument("-V", "--version", action="version", version=f"gridcalc {__version__}")
    return p


def main() -> None:
    """Console-script entry point (``gridcalc-mcp``)."""
    parser = cli_parser()
    args = parser.parse_args()
    if args.app:
        if args.root or args.write or args.trust or args.models:
            parser.error("--app takes no other option: Agent access in the app sets the limits")
        inp, out = _take_stdio()
        serve(Server(Relay()), inp, out)
        return
    root = Path(args.root or ".").resolve()
    if not root.is_dir():
        parser.error(f"not a directory: {root}")
    if args.root is None and root == Path(root.anchor):
        # Desktop clients start servers in `/`, which would allow every file.
        parser.error("started in the filesystem root; name a directory with --root")
    inp, out = _take_stdio()
    ws = Workspace(root, write=args.write, trust=args.trust, models=args.models)
    serve(Server(ws), inp, out)


if __name__ == "__main__":
    main()
