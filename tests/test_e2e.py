"""The real page in a real browser: pytest -m e2e (needs Playwright and Chromium: `playwright install chromium`).

A uvicorn server runs a copy of the app (development mode, so plain-HTTP cookies work on 127.0.0.1) and Chromium
drives the page the way a person does: sign up, upload a Spotify export, open every page, log out and in, change
the password, use a reset link, trade an old saved key for a session, chat, delete everything.

Every test also watches the page the whole time, and fails on any of:
* an uncaught script error, or a console error other than an expected 4xx from the API;
* a Content-Security-Policy violation (something the page tried to load or run that the policy forbids);
* a server error (5xx) answering any request;
* an alert/confirm dialog (what injected script usually reaches for first).

The server can't reach the internet (a dead proxy is set), so artist photos and other lookups fail the way they
would during an outage, and the page has to cope.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid

import pytest

from conftest import PASSWORD, ROOT
from helpers import live_server, skip_or_fail

pytestmark = pytest.mark.e2e
try:
    import playwright.sync_api as playwright_api
except ImportError as _e:  # a laptop without Playwright skips this file; CI fails it
    if os.environ.get("CI"):
        raise
    pytest.skip(f"Playwright isn't installed ({_e})", allow_module_level=True)

NEW_PASSWORD = "copper lantern beside the slow river"
PAGES = ["/home", "/stats/top", "/stats/time", "/stats/decades", "/stats/clock", "/habits/ghosts", "/habits/repeats",
         "/habits/love", "/habits/cleanup", "/explore/discover", "/explore/mixtape", "/explore/local", "/swipe/songs",
         "/social/compare", "/social/you"]
WATCH = """
window.__csp = [];
document.addEventListener("securitypolicyviolation", (e) => window.__csp.push(e.violatedDirective + " " + e.blockedURI));
"""


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    env = {"APP_ENV": "development", "MAIL_BACKEND": "console", "RATE_LIMITS_ENABLED": "0",
           "HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9", "NO_PROXY": "127.0.0.1,localhost"}
    with live_server(tmp_path_factory.mktemp("e2e"), env) as srv:
        yield srv
        assert "Traceback" not in srv.logs(), srv.logs()[-5000:]


@pytest.fixture(scope="module")
def browser():
    with playwright_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # browser not downloaded
            skip_or_fail(f"Chromium isn't available ({e.__class__.__name__}); run `playwright install chromium`")
        yield b
        b.close()


class Watched:
    """A browser tab plus everything that went wrong in it."""

    def __init__(self, context, base: str):
        self.context, self.base = context, base
        self.page = context.new_page()
        self.problems: list[str] = []
        self.page.on("pageerror", lambda e: self.problems.append(f"script error: {e}"))
        self.page.on("dialog", lambda d: (self.problems.append(f"dialog: {d.message}"), d.dismiss()))
        self.page.on("console", self._console)
        self.page.on("response", lambda r: r.status >= 500 and self.problems.append(f"{r.status} {r.url}"))

    def _console(self, msg):
        expected = re.match(r"Failed to load resource: the server responded with a status of 4\d\d", msg.text)
        if msg.type == "error" and not expected:
            self.problems.append(f"console: {msg.text}")

    def goto(self, path: str):
        self.page.goto(self.base + path)
        self.page.wait_for_load_state("networkidle")

    def check(self):
        self.problems += [f"CSP violation: {v}" for v in self.page.evaluate("window.__csp || []")]
        assert self.problems == []


@pytest.fixture
def tab(browser, server):
    """A fresh browser profile (no cookies, no storage) per test; checked for problems at the end."""
    made = []

    def open_tab():
        context = browser.new_context()
        context.add_init_script(WATCH)
        made.append(Watched(context, server.base))
        return made[-1]
    yield open_tab
    for t in made:
        t.check()
        t.context.close()


# ---------- helpers ----------
def sign_up(t: Watched, email: str, *, name: str = "Tester", password: str = PASSWORD):
    t.goto("/")
    t.page.click("#landing-signup-btn")
    form = t.page.locator("#auth-form")
    form.locator("input[name=name]").fill(name)
    form.locator("input[name=email]").fill(email)
    form.locator("input[name=password]").fill(password)
    form.locator("input[name=confirm]").fill(password)
    t.page.click("#auth-submit")
    t.page.wait_for_selector("#auth", state="hidden")
    t.page.wait_for_selector("#upload-form")


def log_in(t: Watched, email: str, password: str):
    t.page.click("#login-btn")
    form = t.page.locator("#auth-form")
    form.locator("input[name=email]").fill(email)
    form.locator("input[name=password]").fill(password)
    t.page.click("#auth-submit")


def upload_sample(t: Watched):
    t.page.set_input_files("#files", str(ROOT / "sample_export.zip"))
    t.page.click("#upload-form button[type=submit]")
    t.page.wait_for_url("**/home")
    t.page.wait_for_load_state("networkidle")


def rendered(t: Watched, path: str):
    """The page's view finished loading and drew its content, not the error box a view that throws leaves behind.

    A view's errors are caught and shown as text (never a script error), so without this a broken page passes."""
    t.page.wait_for_function("() => !document.querySelector('#view .skel-wrap')", timeout=10_000)
    view = t.page.locator("#view")
    error = view.locator(".view-error")
    assert error.count() == 0, f"{path} shows an error: {error.first.inner_text()}"
    assert view.inner_text().strip(), f"{path} rendered nothing"


def logged_in(t: Watched) -> bool:
    return t.page.evaluate("fetch('/api/me', {headers: {'X-Requested-With': 'LinerNotes'}}).then(r => r.status)") == 200


def emailed_link(server, email: str) -> str:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        found = re.findall(rf"Password reset link for {re.escape(email)}: (\S+)", server.logs())
        if found:
            return found[-1]
        time.sleep(0.1)
    raise AssertionError("no reset link in the server log")


def email() -> str:
    return f"e2e-{uuid.uuid4().hex[:10]}@example.com"


# ---------- tests ----------
def test_landing_page_is_clean(tab):
    t = tab()
    t.goto("/")
    assert t.page.title() == "Liner Notes"
    assert t.page.evaluate("document.querySelectorAll('script:not([src])').length") == 0
    assert t.page.evaluate("Object.keys(localStorage).length") == 0  # nothing stored client-side


def test_sign_up_upload_and_open_every_page(tab):
    t = tab()
    sign_up(t, email())
    upload_sample(t)
    for path in PAGES:
        t.goto(path)
        assert t.page.locator("#app").is_visible(), path
        rendered(t, path)
    # The From / To filters reach the stats the page asks for.
    t.goto("/stats/top")
    rendered(t, "/stats/top")
    year = t.page.locator("#f-start option").last.inner_text()  # the latest year in the upload
    with t.page.expect_request(lambda r: "/api/stats/top?" in r.url and f"start={year}" in r.url, timeout=10_000):
        t.page.select_option("#f-start", year)
    t.page.wait_for_load_state("networkidle")
    rendered(t, "/stats/top filtered")
    assert t.page.locator("#view tbody tr").count(), "filtered Top has no rows"
    assert f"From: {year}" in t.page.locator("#filter-chips").inner_text()
    # Client-side navigation too: the sidebar and the tabs, without reloads.
    t.goto("/home")
    t.page.click("#side-nav a[data-sec=stats]")
    t.page.wait_for_url("**/stats/top")
    t.page.click("#tabs a[href='/stats/clock']")
    t.page.wait_for_url("**/stats/clock")
    t.page.go_back()
    t.page.wait_for_url("**/stats/top")
    # The session cookie can't be read by scripts.
    assert "ln_session" not in t.page.evaluate("document.cookie")
    cookie = next(c for c in t.context.cookies() if c["name"] == "ln_session")
    assert cookie["httpOnly"] and cookie["sameSite"] == "Lax"


@pytest.mark.parametrize("viewport", [(1024, 540), (375, 667)], ids=["short-desktop", "phone"])
def test_stats_can_return_to_main_page_with_song_of_the_day(tab, viewport):
    t = tab()
    width, height = viewport
    t.page.set_viewport_size({"width": width, "height": height})
    t.page.route("**/api/song-of-the-day?*", lambda route: route.fulfill(json={"pick": {
        "track": "A Very Long Song Title That Wraps Several Times",
        "artist": "An Artist with a Long Name", "album": "Another Long Name for the Album",
        "url": "https://open.spotify.com/track/test",
    }}))
    sign_up(t, email())
    upload_sample(t)
    t.goto("/stats/top")
    rendered(t, "/stats/top")

    playwright_api.expect(t.page.locator("#side-sotd h3")).to_have_text("A Very Long Song Title That Wraps Several Times")
    main_page = t.page.get_by_role("link", name="Main page")
    playwright_api.expect(main_page).to_be_in_viewport(ratio=1)
    if width <= 800:
        # Swiping the sections must not swipe the main-page link out of view.
        scrolled = t.page.locator("#side-nav").evaluate(
            "(nav) => { nav.scrollLeft = nav.scrollWidth; return nav.scrollLeft }"
        )
        assert scrolled > 0
        playwright_api.expect(main_page).to_be_in_viewport(ratio=1)
    main_page.click()
    t.page.wait_for_url(t.base + "/")
    playwright_api.expect(t.page.locator("#landing")).to_be_visible()


def test_upload_shows_transfer_progress_and_timeout(tab):
    t = tab()
    # Drive the landing page with deterministic browser upload events rather than slow network throttling.
    t.page.add_init_script("""
        const NativeXHR = window.XMLHttpRequest;
        window.XMLHttpRequest = class extends NativeXHR {
            open(method, url) { this.isUpload = url === "/api/upload"; super.open(method, url); }
            send(body) {
                if (!this.isUpload) return super.send(body);
                window.uploadRequest = { timeout: this.timeout, multipart: body instanceof FormData };
                this.upload.dispatchEvent(new ProgressEvent("progress", {lengthComputable: true, loaded: 42, total: 100}));
                window.finishTransfer = () => this.upload.dispatchEvent(new ProgressEvent("load"));
                window.timeoutTransfer = () => this.dispatchEvent(new ProgressEvent("timeout"));
            }
        };
    """)
    t.goto("/")
    t.page.clock.install()
    files = t.page.locator("#guest-files")
    example = {"name": "sample.json", "mimeType": "application/json", "buffer": b"[]"}
    files.set_input_files(example)
    notice = t.page.locator("#toast")
    playwright_api.expect(notice).to_have_text("Uploading 42%…")
    assert t.page.evaluate("window.uploadRequest") == {"timeout": 300_000, "multipart": True}
    t.page.clock.fast_forward(4000)
    playwright_api.expect(notice).to_be_visible()
    files.set_input_files(example)
    playwright_api.expect(notice).to_have_text("An upload is already in progress.")
    t.page.evaluate("window.finishTransfer()")
    playwright_api.expect(notice).to_have_text("Reading your history…")
    t.page.evaluate("window.timeoutTransfer()")
    playwright_api.expect(notice).to_contain_text("Check your history before trying again.")
    files.set_input_files(example)
    playwright_api.expect(notice).to_have_text("Uploading 42%…")
    t.page.evaluate("window.timeoutTransfer()")


def test_dropping_more_files_after_the_history_is_in_uploads_them(tab):
    """Once extended history is in, the drop box shows as done. Dropping files on it anyway used to be ignored
    without a word (issue 16): now they upload and merge, and plays already stored are skipped."""
    t = tab()
    sign_up(t, email())
    upload_sample(t)
    t.goto("/")
    t.page.wait_for_selector("#drop.locked")
    t.page.evaluate("""() => {
      const rows = [{ts: "2026-12-01T10:00:00Z", ms_played: 200000, master_metadata_track_name: "Brand New Song",
                     master_metadata_album_artist_name: "Brand New Artist", master_metadata_album_album_name: "New"}];
      const dt = new DataTransfer();
      dt.items.add(new File([JSON.stringify(rows)], "Streaming_History_Audio_2026.json", {type: "application/json"}));
      const ev = new DragEvent("drop", {dataTransfer: dt, bubbles: true, cancelable: true});
      document.querySelector("#drop").dispatchEvent(ev);
    }""")
    playwright_api.expect(t.page.locator("#drop .drop-title")).to_have_text("1 file(s) ready")
    with t.page.expect_response("**/api/upload") as done:
        t.page.click("#upload-form button[type=submit]")
    assert done.value.status == 200 and done.value.json()["plays_parsed"] == 1


def test_song_of_the_day_card_explains_an_empty_day(tab):
    """The sidebar card on every page. This server has no Spotify keys, so it explains instead of picking."""
    t = tab()
    sign_up(t, email())
    t.goto("/social/you")
    card = playwright_api.expect(t.page.locator("#side-sotd"))
    card.to_contain_text("Upload your streaming history")
    t.goto("/")  # the import page
    upload_sample(t)
    t.goto("/stats/top")
    card.to_be_visible()
    card.to_contain_text("Spotify isn't set up on this server")


def test_log_out_and_back_in(tab):
    t, address = tab(), email()
    sign_up(t, address)
    t.goto("/")
    t.page.click("#logout-btn")
    t.page.wait_for_selector("#login-btn")
    assert not logged_in(t)
    log_in(t, address, "not the right password at all")
    t.page.wait_for_selector("#auth-error:not(:empty)")  # a message in the dialog, which stays open
    assert not logged_in(t)
    t.page.locator("#auth-form input[name=password]").fill(PASSWORD)
    t.page.click("#auth-submit")
    t.page.wait_for_selector("#auth", state="hidden")
    assert logged_in(t)


def test_password_change_logs_out_the_other_devices(tab):
    laptop, phone, address = tab(), tab(), email()
    sign_up(laptop, address)
    phone.goto("/")
    log_in(phone, address, PASSWORD)
    phone.page.wait_for_selector("#auth", state="hidden")
    assert logged_in(phone)

    laptop.goto("/social/you")
    form = laptop.page.locator("#pw-form")
    form.locator("input[name=current_password]").fill(PASSWORD)
    form.locator("input[name=new_password]").fill(NEW_PASSWORD)
    form.locator("input[name=confirm]").fill(NEW_PASSWORD)
    form.locator("button[type=submit]").click()
    laptop.page.wait_for_selector("#toast:has-text('Password changed')")
    assert logged_in(laptop) and not logged_in(phone)

    phone.goto("/")
    log_in(phone, address, NEW_PASSWORD)
    phone.page.wait_for_selector("#auth", state="hidden")
    assert logged_in(phone)


def test_reset_link_from_the_email(tab, server):
    asker, address = tab(), email()
    sign_up(asker, address)
    asker.page.click("#logout-btn")
    asker.page.wait_for_selector("#login-btn")
    asker.page.click("#login-btn")
    asker.page.click("#auth a[data-mode=forgot]")
    asker.page.locator("#auth-form input[name=email]").fill(address)
    asker.page.click("#auth-submit")
    asker.page.wait_for_selector(".auth-sent")
    link = emailed_link(server, address)
    assert "#reset=" in link  # in the fragment: never sent to a server, never in a Referer

    other = tab()  # opened from the mail app, in another browser
    other.page.goto(link.replace(link.split("/#")[0], other.base))
    other.page.wait_for_selector("#auth[open]")
    assert "reset" not in other.page.url  # the token is cleared from the address bar and history at once
    assert other.page.locator("#auth-title").inner_text() == "Choose a new password"
    other.page.locator("#auth-form input[name=password]").fill(NEW_PASSWORD)
    other.page.locator("#auth-form input[name=confirm]").fill(NEW_PASSWORD)
    other.page.click("#auth-submit")
    other.page.wait_for_selector("#auth", state="hidden")
    assert logged_in(other)

    again = tab()  # the link works once
    again.page.goto(link.replace(link.split("/#")[0], again.base))
    again.page.wait_for_selector("#auth[open]")
    again.page.locator("#auth-form input[name=password]").fill(NEW_PASSWORD + " again")
    again.page.locator("#auth-form input[name=confirm]").fill(NEW_PASSWORD + " again")
    again.page.click("#auth-submit")
    again.page.wait_for_selector("#auth-error:has-text('invalid or has expired')")
    assert not logged_in(again)


def test_an_old_saved_key_becomes_a_session_and_is_removed(tab, server):
    key = "old-profile-key-" + uuid.uuid4().hex
    with sqlite3.connect(server.root / "app.db") as db:  # a profile from before sessions, as 0002 left it
        db.execute("INSERT INTO profiles (name, share_code, legacy_key_hash, created_at) VALUES (?, ?, ?, ?)",
                   ("Old Timer", uuid.uuid4().hex, hashlib.sha256(key.encode()).hexdigest(), "2024-01-01 00:00:00"))
    t = tab()
    t.goto("/")
    t.page.evaluate("([k]) => { localStorage.setItem('linernotes.key', k); localStorage.setItem('linernotes.demo', '1'); }",
                    [key])
    t.goto("/")
    t.page.wait_for_function("localStorage.length === 0")
    me = t.page.evaluate("fetch('/api/me', {headers: {'X-Requested-With': 'LinerNotes'}}).then(r => r.json())")
    assert me["name"] == "Old Timer"

    stranger = tab()  # the same key a second time: retired, so nothing
    stranger.goto("/")
    stranger.page.evaluate("([k]) => localStorage.setItem('linernotes.key', k)", [key])
    stranger.goto("/")
    stranger.page.wait_for_function("localStorage.length === 0")
    assert not logged_in(stranger)


def test_names_are_shown_as_text_never_run(tab):
    t = tab()
    name = '<img src=x onerror="alert(1)"><script>alert(2)</script>'
    sign_up(t, email(), name=name)
    upload_sample(t)
    t.goto("/social/you")
    assert name[:20] in t.page.locator("#view h2").inner_text()
    assert t.page.locator("#view img[src=x], #view script").count() == 0


def test_chat_has_one_launcher_and_restores_focus(tab):
    t = tab()
    sign_up(t, email())
    upload_sample(t)

    t.page.wait_for_selector("#chat-fab")
    launcher = t.page.get_by_role("button", name="Ask your data", exact=True)
    assert launcher.count() == 1
    assert launcher.get_attribute("id") == "chat-fab"
    assert launcher.get_attribute("aria-expanded") == "false"
    launcher.click()

    panel = t.page.locator("#chat")
    chat_input = t.page.locator("#chat-input")
    assert panel.is_visible()
    assert t.page.evaluate("() => document.activeElement.id") == "chat-input"
    assert t.page.locator("#chat-fab").get_attribute("aria-expanded") == "true"

    chat_input.press("Escape")
    assert panel.is_hidden()
    assert launcher.get_attribute("aria-expanded") == "false"
    assert t.page.evaluate("() => document.activeElement.id") == "chat-fab"


def test_chat_answers_are_rendered_safely(tab):
    t = tab()
    sign_up(t, email())
    upload_sample(t)
    answer = ("**Top song:** *Song 1*, played `42` times.\n\n- one\n- two\n\n| Song | Plays |\n|---|---|\n| A | 3 |\n\n"
              "<img src=x onerror=alert(1)> [click](javascript:alert(2)) ![x](https://evil.example/t.png)")
    actions = [{"type": "open", "path": "//evil.example/home", "label": "evil"},
               {"type": "open", "path": "javascript:alert(3)", "label": "js"},
               {"type": "open", "path": "/stats/clock", "label": "Clock"}]
    t.page.route("**/api/chat", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps({"reply": answer, "actions": actions})))
    t.page.click("#chat-fab")
    t.page.fill("#chat-input", "What did I play most?")
    t.page.click("#chat-send")
    bot = t.page.locator("#chat-log .msg.bot").last
    bot.locator("table").wait_for()
    assert bot.locator("b").first.inner_text() == "Top song:"
    assert bot.locator("li").count() == 2
    assert bot.locator("img, a, script, iframe").count() == 0
    assert "evil.example/home" not in t.page.url
    t.page.wait_for_url("**/stats/clock")  # only the app's own page was opened


def test_shared_mixtape_page_is_public_and_inert(tab):
    owner = tab()
    sign_up(owner, email())
    upload_sample(owner)
    slug = owner.page.evaluate("""fetch('/api/mixtape', {method: 'POST', headers: {'X-Requested-With': 'LinerNotes',
        'Content-Type': 'application/json'}, body: JSON.stringify({title: '<script>alert(1)</script>Mix',
        tracks: [{track: '<img src=x onerror=alert(2)>', artist: 'Band'}]})}).then(r => r.json()).then(j => j.slug)""")
    visitor = tab()
    visitor.goto(f"/?mixtape={slug}")
    shared = visitor.page.locator("#shared")
    shared.wait_for()
    assert "<script>alert(1)</script>Mix" in shared.inner_text()
    assert shared.locator("img[src=x], script").count() == 0
    assert not logged_in(visitor)


def test_delete_everything(tab):
    t, address = tab(), email()
    sign_up(t, address)
    upload_sample(t)
    t.goto("/social/you")
    t.page.click("#del")
    t.page.click("#del")  # two steps: the first only says what will happen
    t.page.wait_for_selector("#toast:has-text('Everything was deleted')")
    assert not logged_in(t)
    log_in(t, address, PASSWORD)
    t.page.wait_for_selector("#auth-error:not(:empty)")
    assert not logged_in(t)
