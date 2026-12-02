"""A tiny MCP server (stdio, JSON-RPC) that offers the chat's data tools to a local `claude -p` run.

Started by local_claude.py for one question at a time, scoped to one profile via LINERNOTES_PROFILE_ID.
Every tool is the same read-only query the API chat uses (chat.HANDLERS). Nothing here can write.
"""
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

import chat  # noqa: E402  (after .env, so DATABASE_URL is set)
from db import SessionLocal  # noqa: E402

PID = int(os.environ["LINERNOTES_PROFILE_ID"])
TOOLS = [{"name": t["name"], "description": t["description"], "inputSchema": t["input_schema"]} for t in chat.TOOLS]


def call(name, args):
    if name == "open_page":  # the backend reads this call from Claude's output and opens the page
        if args.get("path") not in chat.PAGES:
            raise ValueError("unknown page")
        return {"opened": chat.PAGES[args["path"]]}
    with SessionLocal() as s:
        return chat.HANDLERS[name](s, PID, args)


def handle(msg):
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        result = {"protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "linernotes", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params", {})
        try:
            out = call(p.get("name"), dict(p.get("arguments") or {}))
            result = {"content": [{"type": "text", "text": json.dumps(out, default=str)}]}
        except (KeyError, ValueError, TypeError) as e:
            result = {"content": [{"type": "text", "text": f"Bad input: {e}"}], "isError": True}
    elif method == "ping":
        result = {}
    elif mid is None:
        return None  # notifications need no reply
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main():
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            reply = handle(json.loads(line))
        except json.JSONDecodeError:
            continue
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
