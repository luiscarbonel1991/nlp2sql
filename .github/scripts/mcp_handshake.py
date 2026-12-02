#!/usr/bin/env python3
"""Talk to an MCP server over stdio the way a client does, and print its tools.

Usage: mcp_handshake.py <command> [arguments...]

Sends the handshake and a ``tools/list`` request, and waits for each answer before it
goes on. The input of the server stays open until the last answer has arrived: a stdio
server stops when its input ends and drops the requests it has not answered yet, so
piping every message at once and closing the pipe loses answers on a slow machine.

Prints ``{"server": <name>, "tools": [<sorted names>]}`` and exits 0. Exits 1, with the
reason on stderr, if the server stops early, answers with an error, writes something
that is not the protocol to stdout, or does not exit once its input is closed.

Uses the standard library only, so it runs in an environment that has nothing but the
package under test.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from typing import Any

# The whole conversation, the start of the server included
TIMEOUT_SECONDS = 60

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "mcp-handshake", "version": "0"},
    },
}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
LIST_TOOLS = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}


def send(server: subprocess.Popen, message: dict[str, Any]) -> None:
    server.stdin.write(json.dumps(message) + "\n")
    server.stdin.flush()


def ask(server: subprocess.Popen, request: dict[str, Any]) -> dict[str, Any]:
    """Send ``request`` and return the result of its answer."""
    send(server, request)
    while True:
        line = server.stdout.readline()
        if not line:
            sys.exit(f"the server stopped before answering {request['method']}")
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            sys.exit(f"stdout carries something that is not the protocol: {line.strip()[:200]!r}")
        if message.get("id") != request["id"]:
            continue  # a notification or a log message of the server
        if "error" in message:
            sys.exit(f"{request['method']} answered with an error: {message['error']}")
        return message["result"]


def main(command: list[str]) -> None:
    # stderr is inherited: the logs of the server show up next to this script's own output
    server = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)  # noqa: S603
    watchdog = threading.Timer(TIMEOUT_SECONDS, server.kill)
    watchdog.daemon = True
    watchdog.start()
    try:
        info = ask(server, INITIALIZE)
        send(server, INITIALIZED)
        listed = ask(server, LIST_TOOLS)
        server.stdin.close()
        code = server.wait()
    finally:
        watchdog.cancel()
        if server.poll() is None:
            server.kill()

    if code != 0:
        sys.exit(f"the server exited with code {code} after its input was closed")
    print(json.dumps({"server": info["serverInfo"]["name"], "tools": sorted(tool["name"] for tool in listed["tools"])}))


if __name__ == "__main__":
    if len(sys.argv) < 2:  # noqa: PLR2004
        sys.exit(__doc__)
    main(sys.argv[1:])
