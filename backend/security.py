"""Cryptographic building blocks: random tokens, token digests, PKCE, password hashing and password policy.

Two kinds of secret, two kinds of hashing:

* **Bearer tokens** (sessions, password-reset links, OAuth state) are 256 bits from the OS CSPRNG. A guess is
  hopeless, so a fast hash is the right tool: only their SHA-256 digest is stored, which means a leaked database
  holds nothing that can be replayed, and a lookup by digest leaks nothing through timing.
* **Passwords** are chosen by people and are guessable, so they get a deliberately slow, memory-hard hash:
  Argon2id with the RFC 9106 §4 "second recommended" parameters (t=3, m=64 MiB, p=4, 128-bit salt, 256-bit tag),
  which is above the OWASP Password Storage Cheat Sheet minimum (m=19 MiB, t=2, p=1).
  Hashes written by the old scheme (scrypt, N=2^14) still verify and are upgraded on the next successful login.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import threading
import unicodedata
from collections.abc import Iterable
from contextlib import contextmanager
from typing import NamedTuple

from argon2 import PasswordHasher, profiles
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from config import settings

# ---------------------------------------------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------------------------------------------
TOKEN_BYTES = 32  # 256 bits


def new_token(nbytes: int = TOKEN_BYTES) -> str:
    """A URL-safe random token with `nbytes` of entropy from the OS CSPRNG."""
    return secrets.token_urlsafe(nbytes)


def digest(token: str) -> str:
    """SHA-256 of a high-entropy token, as 64 hex characters. What the database stores instead of the token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def pkce_challenge(verifier: str) -> str:
    """The S256 code challenge for a PKCE code verifier: BASE64URL(SHA256(verifier)), unpadded (RFC 7636 §4.2)."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def pkce_pair() -> tuple[str, str]:
    """(code_verifier, S256 code_challenge) for OAuth PKCE (RFC 7636 §4.1-4.2)."""
    verifier = secrets.token_urlsafe(64)  # 86 characters, inside the 43-128 the RFC allows
    return verifier, pkce_challenge(verifier)


# ---------------------------------------------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------------------------------------------
# Pinned explicitly (not the library default) so a library upgrade can never silently change the parameters;
# raising them later is safe because check_needs_rehash() upgrades each hash at its owner's next login.
_HASHER = PasswordHasher.from_parameters(profiles.RFC_9106_LOW_MEMORY)

# Each Argon2id run takes 64 MiB. Without a cap, a burst of logins could exhaust the server's memory. And the queue
# for those slots is bounded too: request threads waiting for a slot are threads no other request can use (the
# server has a few dozen), so a login flood from many addresses would stall every page. Past the queue, a password
# check is refused at once (HTTP 503, "try again in a moment") instead of waiting.
_hash_slots = threading.BoundedSemaphore(settings.password_hash_concurrency)
HASH_QUEUE_PER_SLOT = 3  # waiting checks allowed per slot: at 50-100 ms a check, well under a second of queueing
_hash_admitted = threading.BoundedSemaphore(settings.password_hash_concurrency * (1 + HASH_QUEUE_PER_SLOT))


class HashingBusy(Exception):
    """Too many password checks are running and waiting already. Answered with 503 and Retry-After."""


@contextmanager
def _hash_slot():
    """Run one password hash or check: admitted if the queue has room, then waiting its turn for a slot."""
    if not _hash_admitted.acquire(blocking=False):
        raise HashingBusy
    try:
        with _hash_slots:
            yield
    finally:
        _hash_admitted.release()

# The previous scheme, kept only to verify hashes written before the upgrade: "scrypt$<salt hex>$<digest hex>".
_LEGACY_SCRYPT = {"n": 2**14, "r": 8, "p": 1}


class Verification(NamedTuple):
    ok: bool
    needs_rehash: bool  # True when the hash should be replaced with one using the current scheme


def normalize_password(password: str) -> str:
    """NFKC-normalize, so the same password typed on different keyboards hashes the same (NIST SP 800-63B-4)."""
    return unicodedata.normalize("NFKC", password)


def hash_password(password: str) -> str:
    """Raises HashingBusy when too many password checks are waiting already."""
    with _hash_slot():
        return _HASHER.hash(normalize_password(password))


def verify_password(password: str, stored: str) -> Verification:
    """Check `password` against a stored hash in constant time. Never raises for a bad or unknown hash; raises
    HashingBusy when too many password checks are waiting already."""
    if stored.startswith("$argon2"):
        try:
            with _hash_slot():
                _HASHER.verify(stored, normalize_password(password))
        except VerifyMismatchError:
            return Verification(False, False)
        except (VerificationError, InvalidHashError):
            return Verification(False, False)
        return Verification(True, _HASHER.check_needs_rehash(stored))
    if stored.startswith("scrypt$"):
        with _hash_slot():  # 16 MiB each: under the same cap
            ok = _verify_legacy_scrypt(password, stored)
        return Verification(ok, ok)  # a hash can only be replaced once the password is known to be right
    return Verification(False, False)


def _verify_legacy_scrypt(password: str, stored: str) -> bool:
    try:
        _, salt_hex, digest_hex = stored.split("$")
        salt, expected = bytes.fromhex(salt_hex), bytes.fromhex(digest_hex)
    except ValueError:
        return False
    # The old code hashed the raw (un-normalized) password, so verify it that way.
    actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, **_LEGACY_SCRYPT)
    return hmac.compare_digest(actual, expected)


_dummy_hash: str | None = None
_dummy_lock = threading.Lock()


def burn_password_check(password: str) -> None:
    """Spend the same time as a real verification. Used when the account doesn't exist, so response timing
    can't reveal which email addresses have accounts."""
    global _dummy_hash
    with _dummy_lock:
        if _dummy_hash is None:
            _dummy_hash = hash_password(new_token())
    verify_password(password, _dummy_hash)


# ---------------------------------------------------------------------------------------------------------------
# Password policy (NIST SP 800-63B-4 §3.1.1.2, final July 2025)
# ---------------------------------------------------------------------------------------------------------------
# * New passwords need at least 8 characters (counted as Unicode code points). NIST asks for 15 when the password
#   is the only factor, as it is here, and 8 when it's one of several; we chose 8 so passwords are easier to pick.
#   The common-password and pattern screening below matters more at this length.
# * At least 64 must be allowed; we allow 256. Any characters are fine, spaces included.
# * No composition rules ("one digit, one symbol") and no forced periodic changes: NIST says SHALL NOT.
# * New passwords are screened against values that are commonly used or expected: a blocklist of common
#   passwords (also when padded with digits/symbols or written in leetspeak), repeated patterns, strings of
#   only a few distinct characters, keyboard and alphabet runs, and context words (the service name, the
#   user's email and name).
# The rules apply only when a password is set. Existing passwords still log in, whatever their length.
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256


class PasswordPolicyError(ValueError):
    """The new password is not acceptable. The message is written for the person choosing it."""


# Common passwords and the words people build them from. Matched against the whole password once padding
# (leading/trailing digits and symbols) is stripped and leetspeak is undone, so "P@ssw0rd!2024-2025" is caught.
COMMON_PASSWORD_BASES = frozenset("""
password passw0rd passwd pass letmein welcome welcomeback admin administrator root login user guest default
changeme secret qwerty qwertyuiop qwertyuiopasdfghjkl asdfgh asdfghjkl zxcvbnm azerty qazwsx qwertz
iloveyou iloveyouforever loveyou lovely love loveme mylove sweetheart darling honey babygirl baby angel
princess prince sunshine shadow master monkey dragon football baseball basketball soccer hockey tennis golf
superman batman spiderman starwars pokemon minecraft fortnite trustno1 whatever freedom killer hunter
hello helloworld welcome1 abc abcdef abcdefg abcdefgh abcdefghijklmnop alphabet iamthebest letmeinnow
michael jennifer jordan jessica ashley daniel thomas charlie robert matthew andrew joshua amanda nicole
summer winter autumn spring flower butterfly cookie chocolate cheese pepper ginger maggie buddy tigger
computer internet google facebook instagram youtube twitter linkedin microsoft apple samsung
music spotify playlist liner linernotes linernote notes song songs album artist mixtape
blink one two three four five six seven eight nine ten zero
correcthorsebatterystaple correcthorse horsebatterystaple
""".split())

# Runs people type without thinking: digits, the alphabet, keyboard rows and columns, and the shifted digit row.
# Each is repeated so a run may wrap around ("789012345"); text is also checked reversed.
_SEQUENCES = tuple(s * 3 for s in (
    "0123456789", "abcdefghijklmnopqrstuvwxyz", "qwertyuiopasdfghjklzxcvbnm", "qwertzuiopasdfghjklyxcvbnm",
    "azertyuiopqsdfghjklmwxcvbn", "1qaz2wsx3edc4rfv5tgb6yhn7ujm8ik9ol0p", "qazwsxedcrfvtgbyhnujmikolp",
    "1q2w3e4r5t6y7u8i9o0p", "zaq1xsw2cde3vfr4bgt5nhy6mju7", "!@#$%^&*()_+", "`1234567890-=",
))
_LEET = str.maketrans({"@": "a", "4": "a", "8": "b", "(": "c", "3": "e", "6": "g", "9": "g", "1": "i", "!": "i",
                       "|": "l", "0": "o", "$": "s", "5": "s", "7": "t", "+": "t", "2": "z"})
_PADDING = re.compile(r"^[\W\d_]+|[\W\d_]+$")  # anything but letters, at either end
_NOT_ALNUM = re.compile(r"[\W_]+")
_SPACE = re.compile(r"\s+")
_MIN_PATTERN = 6  # shorter fragments match a pattern by chance too often to count against a password
_MIN_DISTINCT = 5  # "xxxxxxxxxxxxxxy" or "abababababababc" is length without strength


def _is_repetition(text: str) -> bool:
    """True for text made by repeating a short unit: "aaaaaaaa", "abcabcab", "passwordpassword".

    Text has period k exactly when text[k:] is a prefix of it; any period up to half the length counts."""
    return any(text.startswith(text[k:]) for k in range(1, len(text) // 2 + 1))


def _is_sequence(text: str) -> bool:
    return any(text in seq or text[::-1] in seq for seq in _SEQUENCES)


def _is_pattern(text: str) -> bool:
    return len(text) >= _MIN_PATTERN and (_is_repetition(text) or _is_sequence(text))


def _context_words(context: Iterable[str]) -> set[str]:
    """The service's name plus the user's email, its local part and their name, in comparable forms."""
    words = {"linernotes", "liner", "notes", "spotify", "linernotesspotify"}
    for item in context:
        item = (item or "").casefold().strip()
        local = item.split("@", 1)[0]
        words.update(w for w in (item, local, _NOT_ALNUM.sub("", item), _NOT_ALNUM.sub("", local)) if len(w) >= 3)
    return words


def is_guessable(password: str, context: Iterable[str] = ()) -> bool:
    """True if the whole password is a common password, a simple pattern, a string of only a few distinct
    characters, or the service name or the user's details, also after removing padding ("Password!2024"),
    spaces and leetspeak ("p@ssw0rd").

    Only whole-password matches count, as NIST asks: a passphrase that merely contains a common word is fine."""
    low = normalize_password(password).casefold()
    if len(set(_SPACE.sub("", low))) < _MIN_DISTINCT:
        return True
    base = _PADDING.sub("", low)  # "p@ssw0rd!2024" -> "p@ssw0rd"
    forms = {low, _SPACE.sub("", low), _NOT_ALNUM.sub("", low),
             base, base.translate(_LEET), _NOT_ALNUM.sub("", base), _NOT_ALNUM.sub("", base.translate(_LEET))}
    blocked = COMMON_PASSWORD_BASES | _context_words(context)
    return any(form and (form in blocked or _is_pattern(form)) for form in forms)


def validate_new_password(password: str, *, context: Iterable[str] = ()) -> str:
    """Return the NFKC-normalized password if it may be set, else raise PasswordPolicyError."""
    normalized = normalize_password(password)
    if len(normalized) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(
            f"Use at least {MIN_PASSWORD_LENGTH} characters. A few random words make a strong password that's easy "
            "to remember.")
    if len(normalized) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"Use at most {MAX_PASSWORD_LENGTH} characters.")
    if is_guessable(normalized, context):
        raise PasswordPolicyError("That password is too common or too easy to guess. Try a few random words instead.")
    return normalized
