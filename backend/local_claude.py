"""Local mode: use the Claude Code CLI (`claude -p`) and its existing login instead of an API key.

For running Liner Notes on your own machine only. Turn it on with CLAUDE_LOCAL=1 in .env. It uses whatever
account `claude` is logged into, counts against that plan's limits, and must not back a hosted, multi-user app
(config.py refuses CLAUDE_LOCAL in production). No credentials are read or stored here: the CLI handles its own
login, and the app's own secrets (Spotify, SMTP, Last.fm, database) are kept out of the CLI's environment.
"""
import json
import logging
import os
import shutil
import subprocess  # runs the local `claude` CLI, development only  # nosec B404
import sys
import tempfile
from pathlib import Path

from config import settings

log = logging.getLogger(__name__)

BACKEND = Path(__file__).resolve().parent
TIMEOUT = 180
# The app's credentials: the CLI doesn't need them, so it doesn't get them.
_APP_SECRETS = {"SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "SMTP_USERNAME", "SMTP_PASSWORD", "LASTFM_API_KEY",
                "DATABASE_URL"}


def enabled() -> bool:
    return settings.claude_local and shutil.which("claude") is not None


def _child_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _APP_SECRETS}


def _run(args: list[str], prompt: str) -> list[dict] | None:
    """Run `claude -p` and return its stream-json events, or None if it failed."""
    cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
           "--setting-sources", "", "--strict-mcp-config", *args]
    try:
        # Run in an empty temp folder, so no project's CLAUDE.md or settings are picked up.
        with tempfile.TemporaryDirectory() as cwd:
            # A fixed argument list (no shell); the prompt goes in on stdin. Development only (refused in production).
            r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=TIMEOUT, cwd=cwd,  # noqa: S603  # nosec B603
                               env=_child_env())
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("claude -p failed: %s", e)
        return None
    events = []
    for line in r.stdout.splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    if r.returncode != 0 and not events:
        log.warning("claude -p exited %s: %s", r.returncode, r.stderr[-500:])
        return None
    return events


def _result(events) -> tuple[str | None, bool]:
    for e in reversed(events or []):
        if e.get("type") == "result":
            return e.get("result"), bool(e.get("is_error"))
    return None, True


def ask_text(prompt: str, model: str = "sonnet") -> str | None:
    """One answer, no tools."""
    text, err = _result(_run(["--model", model, "--tools", ""], prompt))
    return None if err or not text else text.strip()


def chat(pid: int, system: str, history: list[dict], model: str = "haiku") -> tuple[str | None, list[str]]:
    """Answer the last question in `history` with the data tools. Returns (reply, pages it asked to open)."""
    mcp = {"mcpServers": {"linernotes": {
        "command": sys.executable, "args": [str(BACKEND / "mcp_server.py")],
        # The data tools need the database (and nothing else secret): pass it to them directly.
        "env": {"LINERNOTES_PROFILE_ID": str(pid), "DATABASE_URL": settings.database_url}}}}
    earlier = history[:-1][-10:]
    prompt = ""
    if earlier:
        prompt = "Earlier in this chat:\n" + "\n".join(
            f"{'Listener' if m['role'] == 'user' else 'You'}: {m['content']}" for m in earlier) + "\n\nNew question: "
    prompt += history[-1]["content"]
    events = _run(["--model", model, "--tools", "", "--mcp-config", json.dumps(mcp),
                   "--allowedTools", "mcp__linernotes", "--permission-mode", "dontAsk",
                   "--system-prompt", system], prompt)
    opened = []
    for e in events or []:
        if e.get("type") == "assistant":
            for b in e.get("message", {}).get("content", []):
                if b.get("type") == "tool_use" and b.get("name") == "mcp__linernotes__open_page":
                    opened.append((b.get("input") or {}).get("path"))
    text, err = _result(events)
    return (None if err else text), [p for p in opened if p]
