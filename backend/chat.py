"""Chat with your listening history.

Claude Haiku 5.5 answers questions by calling the tools below, which run fixed, read-only queries on this
profile's plays. The model never writes SQL and never sees another profile: every tool is scoped to `pid`, which
comes from the caller's session. It can also ask the page to open one of the app's pages ("show me my ghosts"),
but only the fixed list in PAGES.

Tool inputs come from the model, so they're treated as untrusted: every value is converted and range-checked,
and a bad one becomes an error result the model can correct, never a server error. Text in the history (song
and artist names from an upload) can't do more than steer the model's wording: the tools can't write, can't
reach other profiles, and the page escapes the reply before showing it.
"""
import json
import logging
from datetime import date, datetime, timedelta

import anthropic
from sqlalchemy import func, select

import llm
import local_claude
import stats
from db import Play, Profile
from validation import clean_text

log = logging.getLogger("linernotes.chat")

MAX_TURNS = 8  # tool rounds per question; plenty for "find the song, then count it"
MAX_PLAY_LIST = 200
MAX_GROUPS = 400  # periods per grouped answer
HISTORY_MESSAGES = 20  # earlier turns sent with each question
TOOL_ERRORS = (KeyError, ValueError, TypeError, OverflowError, AttributeError)  # bad model input, not server faults

PAGES = {  # path -> label; the only places open_page can send you
    "/home": "Home", "/stats/top": "Top", "/stats/time": "Over time", "/stats/decades": "Decades & genres",
    "/stats/clock": "Clock", "/habits/ghosts": "Ghosts", "/habits/repeats": "Repeats", "/habits/love": "Skips & love",
    "/habits/cleanup": "Clean up", "/explore/discover": "Discover", "/explore/mixtape": "Mixtape",
    "/explore/local": "Local scene", "/social/compare": "Compare", "/social/you": "You",
}

_DATE = {"type": "string", "description": "YYYY-MM-DD, inclusive"}
TOOLS = [
    {"name": "find_songs",
     "description": "Find songs in the listener's history whose title contains the text (case-insensitive). Use this "
                    "first to get the exact title and artist before counting plays of a song. Most played first.",
     "input_schema": {"type": "object", "properties": {
         "title": {"type": "string", "description": "Part of the song title"},
         "artist": {"type": "string", "description": "Optional: part of the artist name, to narrow it down"}},
         "required": ["title"]}},
    {"name": "find_artists",
     "description": "Find artists in the listener's history whose name contains the text. Most played first.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "get_plays",
     "description": "Count plays and minutes, optionally for one exact song and/or artist (use the exact names from "
                    "find_songs / find_artists) and a date range. Returns totals, first and last play, a breakdown by "
                    "period if group_by is set, and the individual play times (newest first) if list_plays is true.",
     "input_schema": {"type": "object", "properties": {
         "track": {"type": "string", "description": "Exact song title"},
         "artist": {"type": "string", "description": "Exact artist name"},
         "start": _DATE, "end": _DATE,
         "group_by": {"type": "string", "enum": ["day", "week", "month", "year", "hour", "weekday"]},
         "list_plays": {"type": "boolean", "description": "Include each play's date and time (up to 200)"}}}},
    {"name": "get_top",
     "description": "Top songs, artists or albums, optionally within a date range.",
     "input_schema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": ["songs", "artists", "albums"]},
         "by": {"type": "string", "enum": ["plays", "minutes"]},
         "start": _DATE, "end": _DATE,
         "artist": {"type": "string", "description": "Optional exact artist, e.g. their top songs"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 50}},
         "required": ["kind"]}},
    {"name": "get_repeat_phases",
     "description": "Stretches where the listener played one song over and over (each play within 2 days of the "
                    "last, 8+ plays). Optionally for one exact song or artist and a date range.",
     "input_schema": {"type": "object", "properties": {
         "track": {"type": "string"}, "artist": {"type": "string"}, "start": _DATE, "end": _DATE,
         "limit": {"type": "integer", "minimum": 1, "maximum": 30}}}},
    {"name": "get_ghosts",
     "description": "Artists the listener played a lot who have barely come up in the last 6 months of their history.",
     "input_schema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 25}}}},
    {"name": "open_page",
     "description": "Open one of the app's pages for the listener, when they ask to see or go to something.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string", "enum": list(PAGES)}},
                      "required": ["path"]}},
]


# ---------- tools ----------
def _text(value) -> str:
    """A text argument from the model, cleaned like any other untrusted text. Control characters would otherwise
    reach the database, and Postgres rejects NUL with an error that isn't a bad-input error."""
    return clean_text(value if isinstance(value, str) else str(value), 300)


def _day(v, end=False):
    if not v:
        return None
    d = date.fromisoformat(str(v)[:10])
    return datetime.combine(d + timedelta(days=1) if end else d, datetime.min.time())


def _where(pid, a):
    conds = [Play.profile_id == pid]
    if a.get("track"):
        conds.append(func.lower(Play.track) == _text(a["track"]).lower())
    if a.get("artist"):
        conds.append(func.lower(Play.artist) == _text(a["artist"]).lower())
    if (start := _day(a.get("start"))):
        conds.append(Play.played_at >= start)
    if (end := _day(a.get("end"), end=True)):
        conds.append(Play.played_at < end)
    return conds


def _like(text):
    t = _text(text).lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{t}%"


def find_songs(s, pid, a):
    q = (select(Play.track, Play.artist, func.count()).where(Play.profile_id == pid,
                                                           func.lower(Play.track).like(_like(a["title"]), escape="\\"))
         .group_by(Play.track, Play.artist).order_by(func.count().desc()).limit(10))
    if a.get("artist"):
        q = q.where(func.lower(Play.artist).like(_like(a["artist"]), escape="\\"))
    return [{"track": t, "artist": ar, "plays": n} for t, ar, n in s.execute(q)]


def find_artists(s, pid, a):
    q = (select(Play.artist, func.count()).where(Play.profile_id == pid,
                                                func.lower(Play.artist).like(_like(a["name"]), escape="\\"))
         .group_by(Play.artist).order_by(func.count().desc()).limit(10))
    return [{"artist": ar, "plays": n} for ar, n in s.execute(q)]


def get_plays(s, pid, a):
    w = _where(pid, a)
    n, ms, first, last = s.execute(select(func.count(), func.sum(Play.ms_played), func.min(Play.played_at),
                                          func.max(Play.played_at)).where(*w)).one()
    out = {"plays": n, "minutes": round((ms or 0) / 60000), "first_play": first and first.isoformat(" ", "minutes"),
           "last_play": last and last.isoformat(" ", "minutes")}
    if n and a.get("group_by"):
        key = {"day": lambda t: t.date().isoformat(),
               "week": lambda t: f"week of {(t.date() - timedelta(days=t.weekday())).isoformat()}",
               "month": lambda t: t.strftime("%Y-%m"), "year": lambda t: str(t.year),
               "hour": lambda t: f"{t.hour:02d}:00",
               "weekday": lambda t: t.strftime("%A")}[a["group_by"]]
        groups: dict[str, list[int]] = {}
        # Streamed in batches: memory holds the groups, not every play.
        for t, m in s.execute(select(Play.played_at, Play.ms_played).where(*w).execution_options(yield_per=5000)):
            g = groups.setdefault(key(t), [0, 0])
            g[0] += 1
            g[1] += m
        ordered = sorted(groups.items())
        out["by_" + a["group_by"]] = [{"period": k, "plays": v[0], "minutes": round(v[1] / 60000)}
                                      for k, v in ordered[:MAX_GROUPS]]
        if len(ordered) > MAX_GROUPS:
            out["note"] = f"showing the first {MAX_GROUPS} of {len(ordered)} periods; narrow the dates for the rest"
    if n and a.get("list_plays"):
        rows = s.execute(select(Play.played_at, Play.track, Play.artist).where(*w)
                         .order_by(Play.played_at.desc()).limit(MAX_PLAY_LIST))
        out["play_times"] = [{"at": t.isoformat(" ", "minutes"), "track": tr, "artist": ar} for t, tr, ar in rows]
        out["play_times_note"] = f"newest first, showing {min(n, MAX_PLAY_LIST)} of {n}"
    return out


def get_top(s, pid, a):
    col = {"songs": (Play.track, Play.artist), "artists": (Play.artist,), "albums": (Play.album, Play.artist)}[a["kind"]]
    order = func.sum(Play.ms_played) if a.get("by") == "minutes" else func.count()
    rows = s.execute(select(*col, func.count(), func.sum(Play.ms_played)).where(*_where(pid, a))
                     .group_by(*col).order_by(order.desc()).limit(max(1, min(int(a.get("limit") or 10), 50))))
    names = {"songs": ("track", "artist"), "artists": ("artist",), "albums": ("album", "artist")}[a["kind"]]
    return [{**dict(zip(names, r[:-2], strict=True)), "plays": r[-2], "minutes": round(r[-1] / 60000)} for r in rows]


def get_repeat_phases(s, pid, a):
    start, end = a.get("start"), a.get("end")
    phases = stats.repeats(s, pid, stats.Filters(), limit=10_000)
    out = [p for p in phases
           if (not a.get("track") or p["track"].lower() == str(a["track"]).lower())
           and (not a.get("artist") or p["artist"].lower() == str(a["artist"]).lower())
           and (not start or p["end"] >= str(start)[:10]) and (not end or p["start"] <= str(end)[:10])]
    return out[:max(1, min(int(a.get("limit") or 10), 30))]


def get_ghosts(s, pid, a):
    return stats.ghosts(s, pid, stats.Filters(), limit=max(1, min(int(a.get("limit") or 10), 25)))


HANDLERS = {"find_songs": find_songs, "find_artists": find_artists, "get_plays": get_plays, "get_top": get_top,
            "get_repeat_phases": get_repeat_phases, "get_ghosts": get_ghosts}


# ---------- the conversation ----------
def _system(s, pid):
    p = s.get(Profile, pid)
    n, first, last = s.execute(select(func.count(), func.min(Play.played_at), func.max(Play.played_at))
                               .where(Play.profile_id == pid)).one()
    span = f"{first:%Y-%m-%d} to {last:%Y-%m-%d}" if n else "no plays uploaded yet"
    return (
        "You are the chat inside Liner Notes, an app that shows a listener their Spotify history. You answer "
        "questions about their listening by calling tools that query their plays.\n\n"
        f"Listener name: {json.dumps(p.name)}. Today is {date.today():%Y-%m-%d}. Their history: {n:,} plays, {span}"
        f"{' (extended export, so skips are exact)' if p.has_extended else ''}.\n\n"
        "How to answer:\n"
        "- Every number must come from a tool result. Never estimate or make one up.\n"
        "- For a song or artist, look it up with find_songs / find_artists first, then use the exact names it "
        "returns. If several match, pick the obvious one or ask which they mean. If none match, say so.\n"
        "- Relative dates use today's date: \"this year\" is the current calendar year. If their history ends "
        "before the period asked about, say so.\n"
        "- When they ask to see or go to a part of the app, call open_page.\n"
        "- Answer briefly and neatly in Markdown: lead with the answer, then a short list or a small table if it "
        "helps. Format dates like \"Jan 15, 2020\". Don't mention tools or how you got the data.\n"
        "- Stick to their listening data and this app. For anything else, say that's outside what you can help with."
    )


def run(s, pid, history: list[dict]) -> dict:
    """history: [{role: user|assistant, content: str}, ...] ending with the user's new question."""
    if not llm.enabled():
        log.info("Chat unavailable: configure ANTHROPIC_API_KEY or enable CLAUDE_LOCAL for local development.")
        return {"reply": "Chat isn't available right now.", "actions": []}
    messages = [{"role": m["role"], "content": str(m["content"])} for m in history[-HISTORY_MESSAGES:]
                if m.get("role") in ("user", "assistant") and str(m.get("content", "")).strip()]
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    if not messages or messages[-1]["role"] != "user":
        return {"reply": "Ask me something about your listening.", "actions": []}
    system, actions = _system(s, pid), []
    if not llm.api_enabled():  # local mode: the Claude Code CLI runs the same tools through mcp_server.py
        reply, opened = local_claude.chat(pid, system, messages)
        actions = [{"type": "open", "path": p, "label": PAGES[p]} for p in opened if p in PAGES]
        return {"reply": reply or "Claude Code didn't answer. Check that `claude` is logged in, then try again.",
                "actions": actions}
    for _ in range(MAX_TURNS):
        try:
            r = llm.client().messages.create(model=llm.CHAT_MODEL, max_tokens=4000, system=system, tools=TOOLS,
                                             output_config={"effort": "low"}, messages=messages)
        except anthropic.RateLimitError:
            return {"reply": "Claude is busy right now. Try again in a moment.", "actions": actions}
        except anthropic.APIConnectionError:
            return {"reply": "Couldn't reach Claude. Check your connection and try again.", "actions": actions}
        except anthropic.APIStatusError as e:
            return {"reply": f"Claude returned an error ({e.status_code}). Try again.", "actions": actions}
        if r.stop_reason == "refusal":
            return {"reply": "I can't help with that one. Ask me about your listening instead.", "actions": actions}
        messages.append({"role": "assistant", "content": r.content})
        calls = [b for b in r.content if b.type == "tool_use"]
        if r.stop_reason != "tool_use" or not calls:
            text = "".join(b.text for b in r.content if b.type == "text").strip()
            return {"reply": text or "I couldn't find an answer to that.", "actions": actions}
        results = []
        for c in calls:  # all results go back in one message
            try:
                if c.name == "open_page":
                    path = c.input.get("path")
                    if path not in PAGES:
                        raise ValueError("unknown page")
                    actions.append({"type": "open", "path": path, "label": PAGES[path]})
                    out = {"opened": PAGES[path]}
                else:
                    out = HANDLERS[c.name](s, pid, dict(c.input))
                results.append({"type": "tool_result", "tool_use_id": c.id, "content": json.dumps(out, default=str)})
            except TOOL_ERRORS as e:
                results.append({"type": "tool_result", "tool_use_id": c.id, "is_error": True,
                                "content": f"Bad input: {str(e)[:200]}"})
        messages.append({"role": "user", "content": results})
    return {"reply": "That took too many steps. Try asking a narrower question.", "actions": actions}
