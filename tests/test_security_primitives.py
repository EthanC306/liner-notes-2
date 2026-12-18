"""Unit tests for the security building blocks: tokens, digests, PKCE, password hashing and policy, input
cleaning, rate limiting, caches and log redaction. Property-based tests (Hypothesis) try thousands of inputs."""
import base64
import hashlib
import re
import string
import threading
import time

import pytest
from argon2 import PasswordHasher
from argon2.profiles import RFC_9106_LOW_MEMORY
from hypothesis import given, settings as hsettings, strategies as st

import ratelimit
import security
import validation
from middleware import redact_url
from mailer import mask_email
from recommend import AnswerCache

B64URL = re.compile(r"^[A-Za-z0-9_-]+$")


# ---------- tokens ----------
def test_tokens_are_256_bit_urlsafe_and_unique():
    tokens = {security.new_token() for _ in range(20_000)}
    assert len(tokens) == 20_000
    for t in list(tokens)[:100]:
        assert len(t) == 43 and B64URL.match(t)
        assert len(base64.urlsafe_b64decode(t + "=")) == 32


def test_digest_is_sha256_hex():
    assert security.digest("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"  # FIPS 180-2
    assert re.fullmatch(r"[0-9a-f]{64}", security.digest(security.new_token()))


def test_constant_time_equals():
    assert security.constant_time_equals("same", "same")
    assert not security.constant_time_equals("same", "Same")
    assert not security.constant_time_equals("a", "ab")
    assert security.constant_time_equals("ünïcödé", "ünïcödé")


# ---------- PKCE (RFC 7636) ----------
def test_pkce_matches_the_rfc_7636_test_vector():
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"  # RFC 7636 Appendix B
    assert security.pkce_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_pkce_pairs():
    unreserved = set(string.ascii_letters + string.digits + "-._~")
    seen = set()
    for _ in range(200):
        verifier, challenge = security.pkce_pair()
        assert 43 <= len(verifier) <= 128 and set(verifier) <= unreserved  # RFC 7636 §4.1
        assert challenge == security.pkce_challenge(verifier) and "=" not in challenge
        assert len(base64.urlsafe_b64decode(challenge + "=")) == 32
        seen.add(verifier)
    assert len(seen) == 200


# ---------- password hashing ----------
def test_argon2id_parameters_and_256_bit_tag():
    stored = security.hash_password("a perfectly fine passphrase")
    m = re.fullmatch(r"\$argon2id\$v=19\$m=(\d+),t=(\d+),p=(\d+)\$([A-Za-z0-9+/]+)\$([A-Za-z0-9+/]+)", stored)
    assert m, stored
    mem, time_cost, lanes, salt, tag = m.groups()
    assert (int(mem), int(time_cost), int(lanes)) == (65536, 3, 4)  # RFC 9106 §4, second recommended option
    assert len(base64.b64decode(salt + "==")) == 16  # 128-bit salt
    assert len(base64.b64decode(tag + "==")) == 32  # 256-bit tag
    assert (RFC_9106_LOW_MEMORY.hash_len, RFC_9106_LOW_MEMORY.salt_len) == (32, 16)


def test_hashes_are_salted():
    assert security.hash_password("same password here") != security.hash_password("same password here")


def test_verify_password():
    stored = security.hash_password("the right one, surely")
    assert security.verify_password("the right one, surely", stored) == (True, False)
    assert security.verify_password("the wrong one, surely", stored) == (False, False)
    assert security.verify_password("", stored) == (False, False)
    for garbage in ("", "plaintext", "$argon2id$v=19$m=1$broken", "scrypt$zz$zz", "scrypt$", "$2b$12$bcrypthash"):
        assert security.verify_password("anything", garbage) == (False, False), garbage


def test_unicode_passwords_are_normalized():
    """The same password typed as composed or decomposed Unicode (or full-width) must log in either way."""
    composed, decomposed = "café au lait s'il vous plait", "cafe\u0301 au lait s'il vous plait"
    assert security.verify_password(decomposed, security.hash_password(composed)).ok
    assert security.verify_password("ｐａｓｓｐｈｒａｓｅ ｈｅｒｅ", security.hash_password("passphrase here")).ok


def test_weaker_argon2_hashes_are_flagged_for_rehash():
    weak = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1).hash("old but valid passphrase")
    assert security.verify_password("old but valid passphrase", weak) == (True, True)


def test_legacy_scrypt_hashes_verify_and_need_rehash():
    salt = bytes(range(16))
    digest = hashlib.scrypt(b"legacy password", salt=salt, n=2**14, r=8, p=1)
    stored = f"scrypt${salt.hex()}${digest.hex()}"
    assert security.verify_password("legacy password", stored) == (True, True)
    assert security.verify_password("legacy passwore", stored) == (False, False)


def test_burn_password_check_does_not_raise():
    security.burn_password_check("whatever")
    security.burn_password_check("")


def test_hashing_concurrency_is_bounded(monkeypatch):
    """At most PASSWORD_HASH_CONCURRENCY Argon2 runs (64 MiB each) at once, however many logins arrive."""
    active, peak, lock = 0, 0, threading.Lock()
    real = security._HASHER

    class Tracking:
        def hash(self, password):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                return real.hash(password)
            finally:
                with lock:
                    active -= 1
    monkeypatch.setattr(security, "_HASHER", Tracking())
    threads = [threading.Thread(target=security.hash_password, args=("concurrent passphrase",)) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    from config import settings
    assert 1 <= peak <= settings.password_hash_concurrency


def test_hashing_sheds_load_past_its_queue(monkeypatch):
    """One slot, room for one more to wait: a third password check is refused at once instead of tying up a thread,
    and every permit comes back afterwards. The legacy scrypt check sits under the same cap."""
    monkeypatch.setattr(security, "_hash_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(security, "_hash_admitted", threading.BoundedSemaphore(2))
    release, started, real = threading.Event(), threading.Event(), security._HASHER

    class Slow:
        def hash(self, password):
            started.set()
            assert release.wait(30)
            return real.hash(password)
    monkeypatch.setattr(security, "_HASHER", Slow())
    running = threading.Thread(target=security.hash_password, args=("first passphrase here",))
    waiting = threading.Thread(target=security.hash_password, args=("second passphrase here",))
    running.start()
    assert started.wait(30)
    waiting.start()
    deadline = time.monotonic() + 30
    while security._hash_admitted._value and time.monotonic() < deadline:  # until the second one is queued
        time.sleep(0.01)
    with pytest.raises(security.HashingBusy):
        security.hash_password("third passphrase here")
    with pytest.raises(security.HashingBusy):
        security.verify_password("third passphrase here", "scrypt$00$00")
    release.set()
    running.join(30)
    waiting.join(30)
    monkeypatch.setattr(security, "_HASHER", real)
    assert security.verify_password("fourth passphrase", security.hash_password("fourth passphrase")).ok
    assert security._hash_admitted._value == 2 and security._hash_slots._value == 1  # nothing leaked


# ---------- password policy ----------
@pytest.mark.parametrize("password", [
    "short", "x" * 14, "password" * 2, "Password12345678!", "P@ssw0rd!2024-2025", "1234567890123456",
    "qwertyuiopasdfghjkl", "zxcvbnmzxcvbnmzxcvbnm", "abcdefghijklmnop", "ponmlkjihgfedcba", "iloveyou12345678",
    "!!!!!!!!!!!!!!!!", "correcthorsebatterystaple", "Correct Horse Battery Staple", "l1n3rn0t3s!!2025",
    "spotify spotify spotify", "x" * 257, "x" * 14 + "y", "a" * 255 + "b", "abababababababc", "ab ab ab ab ab ab ab",
])
def test_policy_refuses(password):
    with pytest.raises(security.PasswordPolicyError):
        security.validate_new_password(password)


@pytest.mark.parametrize("password", [
    "amber falcon over quiet dunes", "correct battery staple horse", "my password is long and silly",
    "Tr0ub4dor&3 but much longer", "日本語のパスワードです、長いです", "🎸🥁🎹 three instruments, one band",
    "    two words    only    ", "abcde" + "x" * 10,
])
def test_policy_accepts(password):
    assert security.validate_new_password(password) == security.normalize_password(password)


def test_policy_uses_context():
    with pytest.raises(security.PasswordPolicyError):
        security.validate_new_password("jane.doe@example.com", context=["jane.doe@example.com"])
    with pytest.raises(security.PasswordPolicyError):
        security.validate_new_password("Jane Doe 2025!!!!!", context=["x@example.com", "Jane Doe"])
    assert security.validate_new_password("Jane Doe walks her dog at dawn", context=["Jane Doe"])


def test_policy_counts_code_points_after_normalization():
    # 9 code points as typed, but 7 once NFKC has composed each "e" + combining accent into "é".
    decomposed = "re\u0301sume\u0301s"
    assert len(decomposed) == 9 and len(security.normalize_password(decomposed)) == 7
    with pytest.raises(security.PasswordPolicyError, match="at least 8"):
        security.validate_new_password(decomposed)


def _naive_is_repetition(text: str) -> bool:
    return any(len(text) % k == 0 and text[:k] * (len(text) // k) == text for k in range(1, len(text) // 2 + 1)) or \
        any(text == (text[:k] * (len(text) // k + 1))[:len(text)] for k in range(1, len(text) // 2 + 1))


@given(st.text(alphabet="ab1", min_size=1, max_size=24))
@hsettings(max_examples=3000, deadline=None)
def test_is_repetition_agrees_with_a_brute_force_check(text):
    assert security._is_repetition(text) == _naive_is_repetition(text)


@given(st.text(max_size=300))
@hsettings(max_examples=1500, deadline=None)
def test_policy_never_crashes(password):
    try:
        out = security.validate_new_password(password, context=["someone@example.com", "Some One"])
    except security.PasswordPolicyError:
        return
    assert security.MIN_PASSWORD_LENGTH <= len(out) <= security.MAX_PASSWORD_LENGTH


# ---------- input cleaning ----------
# Written out separately from validation._STRIP, so a mistake there can't hide here.
FORBIDDEN = {chr(cp) for cp in [*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20), *range(0x7F, 0xA0), 0x200E, 0x200F,
                                *range(0x202A, 0x202F), *range(0x2066, 0x206A), 0xFEFF, 0xFFFE, 0xFFFF]}


@given(st.text(), st.integers(min_value=0, max_value=400))
@hsettings(max_examples=3000, deadline=None)
def test_clean_text_properties(value, max_len):
    out = validation.clean_text(value, max_len)
    assert len(out) <= max_len
    assert not FORBIDDEN & set(out)
    assert "\n" not in out and "\r" not in out and "\t" not in out
    assert out == out.strip()


def test_clean_text_examples():
    assert validation.clean_text("  hello\x00 \u202eworld\n ", 100) == "hello world"
    assert validation.clean_text("👨\u200d👩\u200d👧 family", 100) == "👨\u200d👩\u200d👧 family"  # zero-width joiners stay
    assert validation.clean_text(None, 10) == validation.clean_text(5, 10) == validation.clean_text(["x"], 10) == ""
    assert validation.clean_text("abcdef", 3) == "abc"


@pytest.mark.parametrize("raw,expected", [
    ("Ann@Example.com", "ann@example.com"), ("  x@y.co  ", "x@y.co"), ("a@b", None), ("no-at.example.com", None),
    ("a@b@c.com", None), ("sp ace@x.com", None), ("x@y.com\nBcc: z@w.com", None), ("a" * 250 + "@x.com", None),
    ("ctrl\x07@x.com", None),
])
def test_valid_email(raw, expected):
    assert validation.valid_email(raw) == expected


def test_track_uri():
    good = "spotify:track:" + "a1B2" * 5 + "zz"
    assert validation.track_uri(good) == good
    for bad in (good + "\n", " " + good, good[:-1], "spotify:album:" + "a" * 22, "https://open.spotify.com/x",
                good.replace("a", "-"), None, 5):
        assert validation.track_uri(bad) is None, bad


# ---------- rate limiting (GCRA) ----------
def test_gcra_allows_exactly_the_burst_then_refills_smoothly():
    lim, rl = ratelimit.Limit(5, 10), ratelimit.RateLimiter()
    assert [rl.hit("k", lim, now=100.0) for _ in range(5)] == [0.0] * 5
    assert rl.hit("k", lim, now=100.0) == pytest.approx(2.0)  # one slot refills every 2 s
    assert rl.hit("k", lim, now=101.9) == pytest.approx(0.1)
    assert rl.hit("k", lim, now=102.0) == 0.0
    assert rl.hit("k", lim, now=102.0) > 0
    assert [rl.hit("k", lim, now=200.0) for _ in range(5)] == [0.0] * 5  # fully refilled after a quiet spell
    assert rl.hit("other", lim, now=200.0) == 0.0  # keys are independent


def test_gcra_denied_requests_do_not_count():
    lim, rl = ratelimit.Limit(2, 10), ratelimit.RateLimiter()
    rl.hit("k", lim, now=0.0)
    rl.hit("k", lim, now=0.0)
    for _ in range(100):  # hammering while limited must not push the wait further out
        rl.hit("k", lim, now=1.0)
    assert rl.hit("k", lim, now=5.0) == 0.0


@given(st.lists(st.floats(min_value=0, max_value=1000, allow_nan=False), min_size=1, max_size=200))
@hsettings(max_examples=500, deadline=None)
def test_gcra_never_allows_more_than_limit_in_any_window(times):
    """Within any period-long window, at most `limit` + (window / interval) requests are allowed."""
    lim, rl = ratelimit.Limit(4, 8), ratelimit.RateLimiter()
    allowed = [t for t in sorted(times) if rl.hit("k", lim, now=t) == 0.0]
    for i, start in enumerate(allowed):
        in_window = [t for t in allowed[i:] if t < start + lim.period]
        assert len(in_window) <= 2 * lim.limit


def test_gcra_is_thread_safe():
    lim, rl = ratelimit.Limit(1000, 3600), ratelimit.RateLimiter()
    allowed = []
    lock = threading.Lock()

    def worker():
        ok = sum(1 for _ in range(500) if rl.hit("shared", lim, now=50.0) == 0.0)
        with lock:
            allowed.append(ok)
    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(allowed) == 1000  # 4000 attempts, exactly the burst got through


def test_gcra_forgets_idle_keys():
    lim, rl = ratelimit.Limit(10, 1), ratelimit.RateLimiter()
    for i in range(rl.PRUNE_EVERY - 1):
        rl.hit(f"ip-{i}", lim, now=0.0)
    assert len(rl) == rl.PRUNE_EVERY - 1
    rl.hit("late", lim, now=10.0)  # the sweep runs; everyone else is long idle
    assert len(rl) == 1


@pytest.mark.parametrize("ip,key", [
    ("203.0.113.7", "203.0.113.7"),
    ("2001:db8:1234:5678:aaaa:bbbb:cccc:dddd", "2001:db8:1234:5678::/64"),
    ("2001:db8:1234:5678::1", "2001:db8:1234:5678::/64"),
    ("::ffff:198.51.100.9", "198.51.100.9"),
    ("unknown", "unknown"),
    ("testclient", "testclient"),
])
def test_ip_keys(ip, key):
    assert ratelimit.ip_key(ip) == key


# ---------- other helpers ----------
def test_answer_cache_lru_and_ttl(monkeypatch):
    import recommend
    clock = [1000.0]
    monkeypatch.setattr(recommend.time, "monotonic", lambda: clock[0])
    cache = AnswerCache(max_entries=2, ttl=10)
    k1, k2, k3 = (cache.key([n]) for n in (1, 2, 3))
    cache.put(k1, 1, "a")
    cache.put(k2, 2, "b")
    assert cache.get(k1) == "a"  # k1 is now most recent
    cache.put(k3, 1, "c")  # evicts k2, the least recently used
    assert cache.get(k2) is None and cache.get(k1) == "a" and cache.get(k3) == "c"
    cache.forget(1)
    assert len(cache) == 0
    cache.put(k1, 1, "a")
    clock[0] += 11
    assert cache.get(k1) is None  # expired


def test_answer_cache_keys_depend_on_everything_shown():
    assert AnswerCache.key(["summary", "prompt A"]) != AnswerCache.key(["summary", "prompt B"])
    assert AnswerCache.key({"a": 1, "b": 2}) == AnswerCache.key({"b": 2, "a": 1})


def test_redact_url():
    line = 'GET /api/spotify/callback?state=abc&code=SECRET123&x=1 HTTP/1.1'
    out = redact_url(line)
    assert "SECRET123" not in out and "state=abc" not in out and "x=1" in out
    out = redact_url("/?reset=s3cr1t&token=s3cr2t&key=s3cr3t&friend_key=s3cr4t&code_verifier=s3cr5t")
    assert "s3cr" not in out and out.count("[REDACTED]") == 5


def test_mask_email():
    assert mask_email("ann@example.com") == "a**@example.com"
    assert mask_email("bo@example.com") == "b**@example.com"
    assert "ann" not in mask_email("annabelle@example.com")
