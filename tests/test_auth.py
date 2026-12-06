"""Accounts and sessions: signup, login, logout, password change and reset, lockout, legacy keys, cookies."""
import hashlib
import os
import re
import sqlite3
import threading
from datetime import timedelta
from http.cookies import SimpleCookie

import pytest
from sqlalchemy import select, update

import security
import sessions
from conftest import PASSWORD, make_client, unique_email
from db import Account, AuthSession, LoginThrottle, Profile, SessionLocal, utcnow
from helpers import upload_files

NEW_PASSWORD = "seven lanterns drift past midnight"


def set_cookie_headers(response) -> list[SimpleCookie]:
    out = []
    for raw in response.headers.get_list("set-cookie"):
        c = SimpleCookie()
        c.load(raw)
        out.append((raw, c))
    return out


def session_cookie(response) -> tuple[str, SimpleCookie]:
    for raw, c in set_cookie_headers(response):
        if sessions.COOKIE_NAME in c or sessions.SECURE_COOKIE_NAME in c:
            return raw, c
    raise AssertionError(f"no session cookie in {response.headers.get_list('set-cookie')}")


def session_rows(profile_id: int) -> list[AuthSession]:
    with SessionLocal() as s:
        return list(s.scalars(select(AuthSession).where(AuthSession.profile_id == profile_id)))


def profile_id_for(email: str) -> int:
    with SessionLocal() as s:
        return s.scalar(select(Account.profile_id).where(Account.email == email))


# ---------- signup ----------
def test_signup_sets_a_hardened_session_cookie(client):
    r = client.post("/api/auth/signup", json={"email": unique_email(), "password": PASSWORD, "name": "Ann"})
    assert r.status_code == 200
    raw, cookie = session_cookie(r)
    morsel = cookie[sessions.COOKIE_NAME]
    assert morsel["httponly"] and morsel["samesite"].lower() == "lax" and morsel["path"] == "/"
    assert not morsel["domain"]  # host-only
    assert len(morsel.value) == 43  # 256 bits, base64url
    assert "key" not in r.json() and "token" not in r.text.lower()  # the token is only in the cookie
    assert client.get("/api/me").json()["name"] == "Ann"


def test_https_uses_the_host_prefix_and_secure_flag():
    with make_client(https=True) as c:
        r = c.post("/api/auth/signup", json={"email": unique_email(), "password": PASSWORD})
        raw, cookie = session_cookie(r)
        assert sessions.SECURE_COOKIE_NAME in cookie
        morsel = cookie[sessions.SECURE_COOKIE_NAME]
        assert morsel["secure"] and morsel["path"] == "/" and not morsel["domain"]
        assert c.get("/api/me").status_code == 200
        assert "strict-transport-security" in c.get("/api/me").headers


def test_plain_cookie_name_is_ignored_over_https(client):
    """Over HTTPS only the __Host- cookie counts: a plain-named one could have been planted by a sibling
    subdomain or over plain HTTP."""
    client.post("/api/auth/signup", json={"email": unique_email(), "password": PASSWORD})
    token = client.cookies.get(sessions.COOKIE_NAME)
    with make_client(https=True) as c:
        c.cookies.set(sessions.COOKIE_NAME, token)
        assert c.get("/api/me").status_code == 401


@pytest.mark.parametrize("password,why", [
    ("short", "15"),
    ("fourteen chars", "15"),  # 14
    ("x" * 257, "256"),
    ("passwordpassword", "common"),
    ("Password12345678!", "common"),  # padding around a common word
    ("P@ssw0rd!2024-2025", "common"),  # leetspeak + padding
    ("aaaaaaaaaaaaaaaa", "common"),  # repetition
    ("abcabcabcabcabcabc", "common"),
    ("0123456789012345", "common"),  # sequence
    ("qwertyuiopasdfghjkl", "common"),  # keyboard row
    ("linernotes123456!", "common"),  # the service's name
])
def test_signup_password_policy(client, password, why):
    r = client.post("/api/auth/signup", json={"email": unique_email(), "password": password})
    assert r.status_code == 400, password
    detail = r.json()["detail"]
    assert (why in detail) if why.isdigit() else ("common" in detail or "guess" in detail)


def test_signup_refuses_passwords_built_from_the_users_own_details(client):
    email = unique_email("margaretthatcher")
    local = email.split("@")[0]
    assert client.post("/api/auth/signup", json={"email": email, "password": email}).status_code == 400
    assert client.post("/api/auth/signup", json={"email": email, "password": local + "!!"}).status_code == 400
    r = client.post("/api/auth/signup", json={"email": unique_email(), "password": "Grandmother Rosalind!",
                                              "name": "Grandmother Rosalind"})
    assert r.status_code == 400


def test_signup_accepts_long_passphrases_with_any_characters():
    """No composition rules (NIST SP 800-63B-4): spaces, Unicode, emoji and long passphrases are all fine."""
    long_one = ("Under the amber streetlights we hummed old songs, counting trains that never stopped in our "
                "small town, and promised to remember every chorus we half knew, long after the radio went quiet.")
    for password in ("correct battery staple horse", "çok güzel bir parola 🎵🎶", long_one, long_one[:256]):
        with make_client() as c:
            r = c.post("/api/auth/signup", json={"email": unique_email(), "password": password})
            assert r.status_code == 200, (password, r.text)
            assert c.post("/api/auth/login", json={"email": r.json()["email"], "password": password}).status_code == 200


def test_signup_duplicate_and_bad_email(client, user):
    assert client.post("/api/auth/signup", json={"email": user["email"].upper(), "password": PASSWORD}).status_code == 409
    for bad in ("not-an-email", "a@b", "a b@example.com", "x@example.com\r\nBcc: victim@example.com", "@example.com"):
        assert client.post("/api/auth/signup", json={"email": bad, "password": PASSWORD}).status_code == 400, bad


def test_signup_saves_a_guest_upload(client):
    rows = [{"endTime": "2024-03-01 10:00", "artistName": "A", "trackName": "S", "msPlayed": 99999}]
    client.post("/api/upload", files=upload_files(rows))
    guest = client.get("/api/me").json()
    assert guest["is_guest"]
    r = client.post("/api/auth/signup", json={"email": unique_email(), "password": PASSWORD, "name": "Kept"})
    assert r.json()["saved_guest"] is True
    me = client.get("/api/me").json()
    assert me["has_plays"] and not me["is_guest"] and me["share_code"] == guest["share_code"] and me["name"] == "Kept"


def test_signup_from_the_demo_starts_a_new_profile(client, demo):
    r = client.post("/api/auth/signup", json={"email": unique_email(), "password": PASSWORD})
    assert r.status_code == 200 and r.json()["saved_guest"] is False
    me = client.get("/api/me").json()
    assert not me["is_demo"] and not me["has_plays"]


# ---------- login, logout and sessions ----------
def test_login_replaces_any_session_the_browser_had(user):
    """Session fixation: an attacker plants their own (real) session token in the victim's browser and waits for
    the victim to log in. Login must issue a new token and kill the planted one, not upgrade it."""
    with make_client() as attacker:
        attacker.post("/api/demo")
        planted = attacker.cookies.get(sessions.COOKIE_NAME)
        assert attacker.get("/api/me").status_code == 200
    with make_client() as victim:
        victim.cookies.set(sessions.COOKIE_NAME, planted)
        r = victim.post("/api/auth/login", json={"email": "  " + user["email"].upper(), "password": PASSWORD})
        assert r.status_code == 200 and r.json()["email"] == user["email"]
        fresh = session_cookie(r)[1][sessions.COOKIE_NAME].value
    assert fresh != planted
    with make_client() as attacker:
        attacker.cookies.set(sessions.COOKIE_NAME, planted)
        assert attacker.get("/api/me").status_code == 401
    with make_client() as victim:
        victim.cookies.set(sessions.COOKIE_NAME, fresh)
        assert victim.get("/api/me").json()["email"] == user["email"]


def test_logout_ends_the_session_on_the_server(client, user, new_client):
    phone = new_client()
    phone.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    stolen = client.cookies.get(sessions.COOKIE_NAME)
    assert client.post("/api/auth/logout").json() == {"ok": True}
    assert client.get("/api/me").status_code == 401
    with make_client() as replay:  # the token is dead on the server, not just deleted in the browser
        replay.cookies.set(sessions.COOKIE_NAME, stolen)
        assert replay.get("/api/me").status_code == 401
    assert phone.get("/api/me").status_code == 200  # other devices stay logged in
    assert client.post("/api/auth/logout").json() == {"ok": True}  # logging out twice is harmless


def test_wrong_password_and_unknown_email_look_the_same(client, user, monkeypatch):
    calls = []
    real = security.verify_password
    monkeypatch.setattr(security, "verify_password", lambda *a: calls.append(a) or real(*a))
    wrong = client.post("/api/auth/login", json={"email": user["email"], "password": "not the password at all"})
    unknown = client.post("/api/auth/login", json={"email": unique_email(), "password": "not the password at all"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert len(calls) == 2  # an unknown email still costs one full Argon2 verification, so timing tells nothing


def test_logout_everywhere(client, user, new_client):
    phone = new_client()
    phone.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    assert phone.get("/api/me").status_code == 200
    assert client.post("/api/auth/logout-all").json() == {"ok": True}
    assert client.get("/api/me").status_code == 401 and phone.get("/api/me").status_code == 401
    assert session_rows(profile_id_for(user["email"])) == []


def test_expired_and_tampered_sessions(client, user):
    pid = profile_id_for(user["email"])
    with SessionLocal() as s:
        s.execute(update(AuthSession).where(AuthSession.profile_id == pid)
                  .values(expires_at=utcnow() - timedelta(seconds=1)))
        s.commit()
    assert client.get("/api/me").status_code == 401
    assert session_rows(pid) == []  # an expired session is deleted when it's seen
    for bogus in ("x", "a" * 129, "' OR 1=1 --", "%00"):
        with make_client() as c:
            c.cookies.set(sessions.COOKIE_NAME, bogus)
            assert c.get("/api/me").status_code == 401


def test_sliding_expiry_never_passes_the_absolute_cap(client, user):
    pid = profile_id_for(user["email"])
    now = utcnow()
    with SessionLocal() as s:
        row = s.scalar(select(AuthSession).where(AuthSession.profile_id == pid))
        assert row.kind == sessions.KIND_ACCOUNT and row.absolute_expires_at is not None
        # Pretend the session was last used two hours ago and is an hour from its hard cap.
        row.last_seen_at = now - timedelta(hours=2)
        row.absolute_expires_at = now + timedelta(hours=1)
        s.commit()
    assert client.get("/api/me").status_code == 200
    with SessionLocal() as s:
        row = s.scalar(select(AuthSession).where(AuthSession.profile_id == pid))
        assert row.expires_at <= row.absolute_expires_at
        assert row.last_seen_at > now - timedelta(minutes=1)


def test_stored_secrets_are_digests_only(client, user):
    """The database holds no password, session token or reset token in a usable form."""
    token = client.cookies.get(sessions.COOKIE_NAME)
    client.post("/api/auth/forgot", json={"email": user["email"]})
    with SessionLocal() as s:
        account = s.scalar(select(Account).where(Account.email == user["email"]))
        sess = s.scalar(select(AuthSession).where(AuthSession.profile_id == account.profile_id))
    assert account.password_hash.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
    assert PASSWORD not in account.password_hash
    assert sess.token_hash == security.digest(token) and token not in sess.token_hash
    assert re.fullmatch(r"[0-9a-f]{64}", account.reset_token_hash)


# ---------- password change ----------
def test_change_password(client, user, new_client):
    laptop = new_client()
    laptop.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    bad = client.post("/api/auth/password", json={"current_password": "wrong one entirely", "new_password": NEW_PASSWORD})
    assert bad.status_code == 400
    weak = client.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": "password"})
    assert weak.status_code == 400
    before = client.cookies.get(sessions.COOKIE_NAME)
    ok = client.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": NEW_PASSWORD})
    assert ok.status_code == 200
    assert client.cookies.get(sessions.COOKIE_NAME) != before  # this browser gets a fresh session...
    assert client.get("/api/me").status_code == 200
    assert laptop.get("/api/me").status_code == 401  # ...and every other one is logged out
    assert new_client().post("/api/auth/login", json={"email": user["email"], "password": PASSWORD}).status_code == 401
    assert new_client().post("/api/auth/login", json={"email": user["email"], "password": NEW_PASSWORD}).status_code == 200


def test_change_password_needs_an_account(client, demo):
    r = client.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": NEW_PASSWORD})
    assert r.status_code == 400


# ---------- password reset ----------
def reset_link() -> str:
    import mailer
    assert mailer.outbox, "no email was sent"
    body = mailer.outbox[-1].get_content()
    return re.search(r"(\S+#reset=\S+)", body).group(1)


def test_password_reset(client, user, new_client):
    import mailer
    assert client.post("/api/auth/forgot", json={"email": unique_email()}).json() == {"ok": True}
    assert mailer.outbox == []  # nothing for unknown addresses, and the same answer
    assert client.post("/api/auth/forgot", json={"email": user["email"]}).json() == {"ok": True}
    msg = mailer.outbox[-1]
    assert msg["To"] == user["email"]
    link = reset_link()
    assert link.startswith("http://testserver/#reset=")  # fragment: never sent to servers or in Referer
    token = link.split("#reset=", 1)[1]
    assert len(token) == 43

    stranger = new_client()
    assert stranger.post("/api/auth/reset", json={"token": "bogus" * 5, "password": NEW_PASSWORD}).status_code == 400
    weak = stranger.post("/api/auth/reset", json={"token": token, "password": "password"})
    assert weak.status_code == 400  # a refused password doesn't spend the token
    r = stranger.post("/api/auth/reset", json={"token": token, "password": NEW_PASSWORD})
    assert r.status_code == 200 and r.json()["email"] == user["email"]
    assert stranger.get("/api/me").status_code == 200  # logged in by the reset
    assert client.get("/api/me").status_code == 401  # every other session ended
    assert stranger.post("/api/auth/reset", json={"token": token, "password": NEW_PASSWORD + "x"}).status_code == 400
    assert new_client().post("/api/auth/login", json={"email": user["email"], "password": NEW_PASSWORD}).status_code == 200


def test_password_reset_link_expires(client, user):
    client.post("/api/auth/forgot", json={"email": user["email"]})
    token = reset_link().split("#reset=", 1)[1]
    with SessionLocal() as s:
        s.execute(update(Account).where(Account.email == user["email"])
                  .values(reset_expires=utcnow() - timedelta(seconds=1)))
        s.commit()
    assert client.post("/api/auth/reset", json={"token": token, "password": NEW_PASSWORD}).status_code == 400


def test_a_reset_link_works_once_even_when_submitted_twice_at_once(client, user, new_client):
    """Both requests check the token, spend ~100 ms hashing, then try to spend it: exactly one may succeed. (The
    token used to be checked and cleared in separate steps, so both got in, each with its own session.)"""
    for round_ in range(3):  # the most reset emails one address gets per hour
        client.post("/api/auth/forgot", json={"email": user["email"]})
        token = reset_link().split("#reset=", 1)[1]
        tabs = [new_client(ip=f"10.9.{round_}.{k}") for k in range(2)]
        barrier, codes = threading.Barrier(2), []

        def submit(tab, password, barrier=barrier, codes=codes, token=token):
            barrier.wait()
            codes.append(tab.post("/api/auth/reset", json={"token": token, "password": password}).status_code)

        threads = [threading.Thread(target=submit, args=(tab, f"{NEW_PASSWORD} {k} {round_}"))
                   for k, tab in enumerate(tabs)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        assert sorted(codes) == [200, 400]
        winner = tabs[0] if tabs[0].get("/api/me").status_code == 200 else tabs[1]
        loser = tabs[1] if winner is tabs[0] else tabs[0]
        assert loser.get("/api/me").status_code == 401  # only the winner got a session


def test_password_checks_are_shed_with_a_503_when_the_queue_is_full(client, user, new_client, monkeypatch):
    """A login flood beyond what the server hashes at once gets a quick 503 (retry shortly) instead of tying up
    every request thread; the refused attempt isn't counted as a failed login."""
    full = threading.BoundedSemaphore(1)
    full.acquire()
    monkeypatch.setattr(security, "_hash_admitted", full)
    visitor = new_client(ip="10.8.0.1")
    for path, body in (("/api/auth/login", {"email": user["email"], "password": "not the password at all"}),
                       ("/api/auth/login", {"email": unique_email(), "password": "no such account here"}),
                       ("/api/auth/signup", {"email": unique_email(), "password": PASSWORD})):
        r = visitor.post(path, json=body)
        assert (r.status_code, r.headers.get("retry-after")) == (503, "2"), r.text
        assert "Try again" in r.json()["detail"]
    with SessionLocal() as s:
        assert s.get(LoginThrottle, security.digest(f"login:{user['email']}")) is None  # no failure recorded
    full.release()
    assert visitor.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD}).status_code == 200


def legacy_scrypt_hash(password: str) -> str:
    """A hash in the format the app used before Argon2id: scrypt$<salt hex>$<digest hex>."""
    salt = os.urandom(16)
    return f"scrypt${salt.hex()}${hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()}"


@pytest.mark.parametrize("busy", [False, True], ids=["upgraded", "hashing-busy"])
def test_logging_in_upgrades_an_old_hash_unless_hashing_is_busy(user, new_client, monkeypatch, busy):
    with SessionLocal() as s:
        s.execute(update(Account).where(Account.email == user["email"]).values(
            password_hash=legacy_scrypt_hash(PASSWORD)))
        s.commit()
    if busy:  # the check gets a slot, the upgrade doesn't: the login still works, the upgrade waits for next time
        def refuse(password):
            raise security.HashingBusy
        monkeypatch.setattr(security, "hash_password", refuse)
    r = new_client(ip="10.7.0.1").post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    assert r.status_code == 200, r.text
    with SessionLocal() as s:
        stored = s.scalar(select(Account.password_hash).where(Account.email == user["email"]))
    assert stored.startswith("scrypt$" if busy else "$argon2id$v=19$m=65536,t=3,p=4$")


def test_signup_hashes_before_it_writes(client, monkeypatch):
    """Hashing takes ~100 ms, longer when queued. Signup does it before its first write, so meanwhile it holds no
    write lock: on SQLite one would make every other writing request wait behind it."""
    from db import engine
    if engine.dialect.name != "sqlite":
        pytest.skip("SQLite's database-wide write lock is what this checks")
    real, writable = security.hash_password, []

    def hash_while_another_request_writes(password):
        other = sqlite3.connect(engine.url.database, timeout=0)  # don't wait: fail if the lock is held
        try:
            other.execute("BEGIN IMMEDIATE")  # take the write lock, as another request's first write would
            other.rollback()
            writable.append(True)
        except sqlite3.OperationalError:
            writable.append(False)
        finally:
            other.close()
        return real(password)

    monkeypatch.setattr(security, "hash_password", hash_while_another_request_writes)
    r = client.post("/api/auth/signup", json={"email": unique_email(), "password": PASSWORD})
    assert r.status_code == 200 and writable == [True]


def test_reset_emails_are_rate_limited_per_address(client, user):
    statuses = [client.post("/api/auth/forgot", json={"email": user["email"]}).status_code for _ in range(4)]
    assert statuses == [200, 200, 200, 429]


def test_reset_links_use_public_url_never_the_host_header(client, user, monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "public_url", "https://linernotes.example.com")
    client.post("/api/auth/forgot", json={"email": user["email"]}, headers={"Host": "evil.example"})
    assert reset_link().startswith("https://linernotes.example.com/#reset=")


def test_production_without_public_url_sends_no_link(client, user, monkeypatch):
    import mailer
    from config import settings
    monkeypatch.setattr(settings, "env", "production")
    monkeypatch.setattr(settings, "public_url", None)
    assert client.post("/api/auth/forgot", json={"email": user["email"]}).json() == {"ok": True}
    assert mailer.outbox == []


# ---------- brute force ----------
def test_lockout_after_repeated_failures(client, user, monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "rate_limits_enabled", False)  # isolate the per-address lockout
    wrong = {"email": user["email"], "password": "definitely not it"}
    for _ in range(settings.login_max_failures):
        assert client.post("/api/auth/login", json=wrong).status_code == 401
    locked = client.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    assert locked.status_code == 429 and int(locked.headers["retry-after"]) >= 1
    # Unknown addresses lock exactly the same way, so lockout doesn't reveal which addresses have accounts.
    nobody = unique_email()
    for _ in range(settings.login_max_failures):
        client.post("/api/auth/login", json={"email": nobody, "password": "x" * 20})
    assert client.post("/api/auth/login", json={"email": nobody, "password": "x" * 20}).status_code == 429
    # When the lock runs out, the right password works and the failure count is cleared.
    with SessionLocal() as s:
        s.execute(update(LoginThrottle).values(locked_until=utcnow() - timedelta(seconds=1)))
        s.commit()
    assert client.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD}).status_code == 200
    with SessionLocal() as s:
        assert s.get(LoginThrottle, security.digest(f"login:{user['email']}")) is None


def test_lockout_grows_but_is_capped(client, user, monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "rate_limits_enabled", False)
    key = security.digest(f"login:{user['email']}")
    for _ in range(settings.login_max_failures + 12):
        with SessionLocal() as s:  # skip the waiting: let every attempt through to count as a failure
            s.execute(update(LoginThrottle).values(locked_until=None))
            s.commit()
        client.post("/api/auth/login", json={"email": user["email"], "password": "definitely not it"})
    with SessionLocal() as s:
        row = s.get(LoginThrottle, key)
        wait = (row.locked_until - row.last_failure_at).total_seconds()
    assert settings.login_lockout_seconds < wait <= settings.login_lockout_max_seconds


def test_concurrent_failures_are_all_counted(user, monkeypatch):
    """The failure counter is an atomic upsert: parallel wrong guesses can't overwrite each other's count."""
    from config import settings
    monkeypatch.setattr(settings, "rate_limits_enabled", False)
    monkeypatch.setattr(settings, "login_max_failures", 100)

    def guess():
        with make_client() as c:
            c.post("/api/auth/login", json={"email": user["email"], "password": "parallel wrong guess"})
    threads = [threading.Thread(target=guess) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with SessionLocal() as s:
        assert s.get(LoginThrottle, security.digest(f"login:{user['email']}")).failures == 8


def test_auth_endpoints_are_rate_limited_per_ip(client):
    statuses = [client.post("/api/auth/login", json={"email": unique_email(), "password": "x" * 20}).status_code
                for _ in range(11)]
    assert statuses[:10] == [401] * 10 and statuses[10] == 429


# ---------- legacy keys ----------
def make_legacy_profile(key: str) -> int:
    import auth
    with SessionLocal() as s:
        p = Profile(name="Old", share_code=auth.new_share_code(), legacy_key_hash=security.digest(key))
        s.add(p)
        s.commit()
        return p.id


def test_legacy_key_exchange_works_once(client, new_client):
    key = "old-profile-key-" + security.new_token(8)
    pid = make_legacy_profile(key)
    r = client.post("/api/auth/legacy", json={"key": key})
    assert r.status_code == 200 and r.json()["name"] == "Old"
    assert client.get("/api/me").status_code == 200
    assert new_client().post("/api/auth/legacy", json={"key": key}).status_code == 401  # retired
    with SessionLocal() as s:
        assert s.get(Profile, pid).legacy_key_hash is None


def test_legacy_key_exchange_race_has_one_winner(monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "rate_limits_enabled", False)
    key = "racing-key-" + security.new_token(8)
    make_legacy_profile(key)
    results, barrier = [], threading.Barrier(6)

    def exchange():
        with make_client() as c:
            barrier.wait()
            results.append(c.post("/api/auth/legacy", json={"key": key}).status_code)
    threads = [threading.Thread(target=exchange) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [200] + [401] * 5


def test_public_demo_keys_never_log_in(client):
    for key in ("demo-listener", "demo-friend", "short", "x" * 200):
        assert client.post("/api/auth/legacy", json={"key": key}).status_code in (401, 422), key
