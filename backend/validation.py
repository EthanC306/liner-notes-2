"""Input cleaning shared by the API, auth and the export parser.

Text that people or files give us is shown back on pages, stored in the database and sent to Claude, so it is
cleaned once on the way in:
* control characters are removed (NUL in particular: Postgres rejects it, so it would surface as a 500);
* bidirectional-override characters are removed, so a name can't render reversed or disguised ("Trojan Source"
  style spoofing); zero-width joiners stay, because emoji sequences need them;
* the result is trimmed to the column's length.
HTML escaping is NOT done here: the frontend escapes at render time, which is the only place that knows the context.
"""
from __future__ import annotations

import re

# C0 controls (tab/newline/return become spaces below), DEL, C1 controls, bidi embeddings/overrides/isolates,
# LRM/RLM, the byte-order mark and Unicode noncharacters U+FFFE/U+FFFF: a str.translate table deleting exactly
# these code points.
_STRIP = dict.fromkeys([*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20), *range(0x7F, 0xA0), 0x200E, 0x200F,
                        *range(0x202A, 0x202F), *range(0x2066, 0x206A), 0xFEFF, 0xFFFE, 0xFFFF])
_SPACES = re.compile(r"[\t\n\r\u2028\u2029]+")

EMAIL_MAX = 254  # RFC 5321 path limit

# A Spotify track URI is "spotify:track:" + a 22-character base62 ID. Anything else in an export is dropped, so
# the "paste into Spotify" exports can't carry injected lines or links.
# Patterns here are applied with fullmatch: with match, "$" also accepts a trailing newline ("uri\n").
SPOTIFY_TRACK_URI = re.compile(r"spotify:track:[0-9A-Za-z]{22}")

# The year a date starts with ("2024-05-01", "2024"). ASCII digits only: str.isdigit() also accepts "²⁰²⁴", which
# int() then rejects, and \d in a str pattern matches the digits of every script.
_YEAR = re.compile(r"[0-9]{4}")


def clean_text(value: object, max_len: int) -> str:
    """A safe, trimmed single-line string from untrusted input (non-strings become "")."""
    if not isinstance(value, str):
        return ""
    return _SPACES.sub(" ", value).translate(_STRIP).strip()[:max_len].strip()


def normalize_email(raw: str) -> str:
    return raw.strip().lower()


def valid_email(raw: str) -> str | None:
    """The normalized address if it looks deliverable, else None. (Real proof needs a confirmation email.)"""
    email = normalize_email(raw)
    if len(email) > EMAIL_MAX or not email.isprintable() or not _looks_like_address(email):
        return None
    return email


def _looks_like_address(email: str) -> bool:
    """local@domain.tld: exactly one "@", no whitespace, something before the "@", and a "." inside the domain with
    something on both sides. Plain string checks rather than a regex, so there is no backtracking to blow up."""
    local, _, domain = email.partition("@")
    return bool(local) and "@" not in domain and "." in domain[1:-1] and not any(c.isspace() for c in email)


def track_uri(value: object) -> str | None:
    return value if isinstance(value, str) and SPOTIFY_TRACK_URI.fullmatch(value) else None


def year_of(value: object) -> int | None:
    """The year an ISO date string starts with, or None. Spotify reports an unknown release date as "0000", and
    anything before 1000 is treated the same way."""
    match = _YEAR.match(value) if isinstance(value, str) else None
    year = int(match.group()) if match else 0
    return year if year >= 1000 else None
