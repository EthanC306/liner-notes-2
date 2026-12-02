"""Claude, for everything AI in Liner Notes.

  * Sonnet 5.5 writes recommendation notes, mixtape liner notes and the summary (`ask_json` / `ask_text`).
  * Haiku 5.5 runs the data chat (see chat.py), which needs many quick tool calls.

Uses ANTHROPIC_API_KEY from .env. Without one, CLAUDE_LOCAL=1 uses the Claude Code CLI's own login instead (your
machine only; see local_claude.py). With neither, every AI feature falls back to its plain version.
"""
import json
import logging
import os

import anthropic

import local_claude

log = logging.getLogger(__name__)

WRITER_MODEL = "claude-sonnet-5-5"
CHAT_MODEL = "claude-haiku-5-5"

_client: anthropic.Anthropic | None = None


def api_enabled() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY"))


def enabled() -> bool:
    return api_enabled() or local_claude.enabled()


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(timeout=60.0, max_retries=2)
    return _client


def ask_text(prompt: str, max_tokens: int = 4000) -> str | None:
    """One Sonnet answer as plain text, or None when Claude isn't set up, refused or failed (callers fall back)."""
    if not api_enabled():
        return local_claude.ask_text(prompt, "sonnet") if local_claude.enabled() else None
    try:
        # Server-side fallback: if Sonnet 5.5 declines on a safety classifier, the API reruns the request on a fallback
        # model inside the same call. Effort low: these are short writing jobs, not hard reasoning.
        r = client().beta.messages.create(
            model=WRITER_MODEL, max_tokens=max_tokens,
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": prompt}],
        )
    except anthropic.APIConnectionError:
        log.warning("Claude unreachable")
        return None
    except anthropic.APIStatusError as e:
        log.warning("Claude error %s: %s", e.status_code, e.message)
        return None
    if r.stop_reason in ("refusal", "max_tokens"):
        return None
    return "".join(b.text for b in r.content if b.type == "text").strip() or None


def ask_json(prompt: str, max_tokens: int = 4000):
    """Like ask_text, but parses the JSON object in the answer. None if there isn't a valid one."""
    text = ask_text(prompt + "\n\nReply with only the JSON object, no other text.", max_tokens)
    if not text:
        return None
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
