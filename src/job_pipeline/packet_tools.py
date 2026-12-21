"""The tools Gemini CLI builds a packet with, as an MCP server on stdin and stdout.

gemini_agent turns every tool of Gemini CLI's own off and gives it these instead: plans_agent.Tools,
which read, write and edit files in the packet alone and run its Python scripts in bubblewrap, with
no network and none of this process's environment. `python -I -m job_pipeline.packet_tools PACKET`.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import BinaryIO

from .plans_agent import SCRIPT_SECONDS, Refused, Tools

PROTOCOL = "2025-06-18"  # what this answers a client that names no version
METHOD_NOT_FOUND, INVALID_PARAMS = -32601, -32602


def _schema(required: tuple[str, ...], **properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(required)}


def _text(about: str) -> dict:
    return {"type": "string", "description": about}


_PATH = _text("The file's path in the folder")
# name -> (what it does, its arguments)
TOOLS = {
    "list_files": (
        "List the files under a folder, with their sizes.",
        _schema((), path=_text('The folder; "." (the default) is all of them')),
    ),
    "read_file": (
        "Read a text file. A long one comes in parts. Word and PDF files need a script.",
        _schema(("path",), path=_PATH,
                part={"type": "integer", "description": "Which part of a long file; 1 is first"}),
    ),
    "write_file": (
        "Save text as a file, making its folders and replacing what was there.",
        _schema(("path", "content"), path=_PATH, content=_text("The file's whole text")),
    ),
    "edit_file": (
        "Replace a piece of a text file.",
        _schema(("path", "old", "new"), path=_PATH,
                old=_text("The text to replace, which must occur exactly once"),
                new=_text("What replaces it")),
    ),
    "run_python": (
        f"Run a Python script from the folder, in it, for at most {SCRIPT_SECONDS} seconds, and "
        "get its output. python-docx (docx), lxml and pypdf are installed; there is no network.",
        _schema(("path",), path=_text("The script's path in the folder"),
                args={"type": "array", "items": {"type": "string"},
                      "description": "Its arguments"}),
    ),
}  # fmt: skip


def _action(name: str, given: Mapping) -> dict:
    """A tool call as the action plans_agent.Tools does."""
    path = given.get("path")
    if name == "list_files":
        return {"tool": "list", "path": path or "."}
    if name == "read_file":
        part = given.get("part")
        return {"tool": "read", "path": path, "args": [] if part is None else [str(part)]}
    if name == "write_file":
        if not isinstance(given.get("content"), str):
            raise Refused("give the file's text as content")
        return {"tool": "write", "path": path, "content": given["content"]}
    if name == "edit_file":
        if not isinstance(given.get("new"), str):
            raise Refused("give the text that replaces it as new")
        return {"tool": "edit", "path": path, "old": given.get("old"), "content": given["new"]}
    return {"tool": "python", "path": path, "args": given.get("args")}


def call(tools: Tools, name: str, given: Mapping) -> dict:
    """What came of one tool call, as MCP's result."""
    try:
        said, failed = tools.do(_action(name, given)), False
    except Refused as e:
        said, failed = str(e), True
    return {"content": [{"type": "text", "text": said}], "isError": failed}


def answer(tools: Tools, message: object) -> dict | None:
    """The reply to one JSON-RPC message; None for one that takes none."""
    if not isinstance(message, dict) or "id" not in message or "method" not in message:
        return None
    method, params = message["method"], message.get("params")
    params = params if isinstance(params, dict) else {}
    reply = {"jsonrpc": "2.0", "id": message["id"]}
    if method == "initialize":
        reply["result"] = {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "packet", "version": "1"},
        }
    elif method == "ping":
        reply["result"] = {}
    elif method == "tools/list":
        reply["result"] = {
            "tools": [
                {"name": name, "description": about, "inputSchema": schema}
                for name, (about, schema) in TOOLS.items()
            ]
        }
    elif method != "tools/call":
        reply["error"] = {"code": METHOD_NOT_FOUND, "message": "no such method"}
    elif params.get("name") not in TOOLS:
        reply["error"] = {"code": INVALID_PARAMS, "message": "no such tool"}
    else:
        given = params.get("arguments")
        reply["result"] = call(tools, params["name"], given if isinstance(given, dict) else {})
    return reply


def serve(packet: Path, requests: BinaryIO, replies: BinaryIO) -> None:
    """Answer each line of requests until they end."""
    tools = Tools(packet)
    for line in requests:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        reply = answer(tools, message)
        if reply is not None:
            replies.write(json.dumps(reply).encode("ascii") + b"\n")
            replies.flush()


if __name__ == "__main__":
    serve(Path(sys.argv[1]), sys.stdin.buffer, sys.stdout.buffer)
