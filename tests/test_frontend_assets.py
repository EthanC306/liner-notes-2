"""Static checks on the frontend.

* Vendored third-party files are byte-for-byte the releases listed in frontend/vendor/README.md (SHA-256).
* The page loads nothing from other origins and has no inline script, event-handler attributes or javascript:
  URLs: the Content-Security-Policy would block them, so they'd be either an attack or a silent bug.
* Limits the page and the server must agree on (password length, field sizes, error codes) do agree.
* The JavaScript unit tests in tests/frontend run here too, when Node.js is installed.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

import middleware
import security
import spotify
from db import Profile
from validation import EMAIL_MAX

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
VENDOR = FRONTEND / "vendor"


def static_file(url: str) -> Path:
    """The file a /static/ URL serves."""
    assert url.startswith("/static/"), url
    return FRONTEND / url.removeprefix("/static/")


# ---------- vendored files ----------
def vendor_sums() -> dict[str, str]:
    readme = (VENDOR / "README.md").read_text()
    block = re.search(r"SHA-256:\s*```\n(.*?)```", readme, re.S).group(1)
    return {name: digest for digest, name in (line.split() for line in block.strip().splitlines())}


def test_vendored_files_are_the_upstream_releases():
    sums = vendor_sums()
    assert len(sums) == 5
    for name, expected in sums.items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == expected, name


def test_every_vendored_file_is_accounted_for():
    present = {str(p.relative_to(VENDOR)) for p in VENDOR.rglob("*") if p.is_file()}
    licenses = {p for p in present if p.endswith(("LICENSE.md", "OFL.txt"))}
    assert present == set(vendor_sums()) | licenses | {"README.md"}


# ---------- the page ----------
class Page(HTMLParser):
    """Collects what index.html loads and anything that would run script."""

    def __init__(self):
        super().__init__()
        self.scripts: list[dict] = []
        self.inline_script = False
        self.stylesheets: list[dict] = []
        self.handlers: list[tuple[str, str]] = []
        self.loads: list[str] = []  # URLs the browser fetches as part of the page
        self.links: list[dict] = []  # <a> and <form> targets: navigation, not loading
        self.fields: dict[str, dict] = {}
        self._in_script = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.handlers += [(tag, k) for k in a if k.lower().startswith("on")]
        if tag in ("a", "form"):
            self.links.append({"tag": tag, **a})
        else:
            self.loads += [v for k, v in a.items() if k in ("href", "src", "srcset", "poster", "data") and v]
        if tag == "script":
            self.scripts.append(a)
            self._in_script = True
        elif tag == "link":
            self.stylesheets.append(a)
        elif tag in ("input", "textarea") and (a.get("name") or a.get("id")):
            self.fields[a.get("name") or a.get("id")] = a

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_script = False

    def handle_data(self, data):
        if self._in_script and data.strip():
            self.inline_script = True


@pytest.fixture(scope="module")
def page() -> Page:
    p = Page()
    p.feed((FRONTEND / "index.html").read_text())
    return p


def test_scripts_are_same_origin_files(page):
    assert [s["src"] for s in page.scripts] == ["/static/vendor/chart.umd.min.js", "/static/lib.js", "/static/app.js"]
    assert not page.inline_script
    assert all(static_file(s["src"]).is_file() for s in page.scripts)


def test_everything_the_page_loads_is_a_same_origin_file(page):
    assert page.stylesheets and page.loads
    assert all(static_file(url).is_file() for url in page.loads)
    css = (FRONTEND / "styles.css").read_text()
    assert "@import" not in css
    urls = re.findall(r"""url\(\s*["']?([^"')]+)""", css)
    fonts = [u for u in urls if not u.startswith("data:image/")]  # inline icons; the CSP allows data: images
    assert fonts and all(static_file(u).is_file() for u in fonts)


def test_no_inline_handlers_or_script_urls(page):
    assert page.handlers == []
    targets = [link.get("href") or link.get("action") or "" for link in page.links]
    assert not [u for u in targets if re.match(r"(?i)^\s*(javascript|data|vbscript):", u)]
    # Links to other sites (Spotify's privacy page) are plain https, and a new tab never gets window.opener.
    assert all(u.startswith(("/", "#", "https://")) or not u for u in targets)
    for link in page.links:
        if link.get("target") == "_blank":
            assert {"noopener", "noreferrer"} <= set(link.get("rel", "").split()), link


def test_scripts_have_no_dynamic_code():
    for name in ("app.js", "lib.js"):
        source = (FRONTEND / name).read_text()
        for pattern in (r"\beval\s*\(", r"\bnew\s+Function\s*\(", r"document\.write", r"\.outerHTML\s*=",
                        r"set(Timeout|Interval)\(\s*[\"'`]"):
            assert not re.search(pattern, source), (name, pattern)
        # insertAdjacentHTML only ever gets a fixed string, never data.
        for call in re.finditer(r"insertAdjacentHTML\(\s*\"[a-z]+\",\s*(.)", source):
            assert call.group(1) in "'\"", (name, call.group(0))


# ---------- the page and the server agree ----------
def test_password_rules_match(page):
    app = (FRONTEND / "app.js").read_text()
    assert int(re.search(r"const MIN_PASSWORD = (\d+);", app).group(1)) == security.MIN_PASSWORD_LENGTH
    assert int(page.fields["password"]["maxlength"]) == security.MAX_PASSWORD_LENGTH
    assert f"At least {security.MIN_PASSWORD_LENGTH} characters" in (FRONTEND / "index.html").read_text()


def test_field_limits_match(page):
    assert int(page.fields["email"]["maxlength"]) == EMAIL_MAX
    assert int(page.fields["name"]["maxlength"]) == Profile.__table__.c.name.type.length
    assert int(page.fields["chat-input"]["maxlength"]) == 4000  # ChatMsg's limit for a question


def test_spotify_error_codes_match():
    lib = (FRONTEND / "lib.js").read_text()
    block = re.search(r"const SPOTIFY_ERRORS = \{(.*?)\n  \};", lib, re.S).group(1)
    assert set(re.findall(r"^\s{4}(\w+):", block, re.M)) == spotify.ERROR_CODES


def view_names(app: str, table: str) -> set[str]:
    """The page functions defined in `const <table> = { async name(v) {...}, ... };`."""
    start = app.index(f"const {table} = {{")
    end = app.index("\n};", start)
    return set(re.findall(r"^  async (\w+)\(v\)", app[start:end], re.M))


def test_every_page_in_the_navigation_has_a_view():
    """The Repeats page once sat in the Spotify-only views by mistake, so it was blank for everyone with history."""
    app = (FRONTEND / "app.js").read_text()
    sections = app[app.index("const SECTIONS = ["):app.index("\n];", app.index("const SECTIONS = ["))]
    pages = set(re.findall(r'\{ id: "(\w+)", label: "[^"]+"(?:, filtered: true)? \}', sections))
    quick = set(re.search(r"const QUICK_PAGES = new Set\(\[(.*?)\]\)", app).group(1).replace('"', "").replace(" ", "")
                .split(","))
    assert len(pages) == 16
    assert pages == view_names(app, "VIEWS")
    assert view_names(app, "QUICK_VIEWS") <= quick  # quick versions only for pages that work without history


def nav_sections() -> dict[str, list[str]]:
    """Section id -> its page ids, from `const SECTIONS = [...]` in app.js."""
    app = (FRONTEND / "app.js").read_text()
    start = app.index("const SECTIONS = [")
    block = app[start:app.index("\n];", start)]
    sections = re.findall(r'^  \{ id: "(\w+)", label: "[^"]+", pages: \[(.*?)\] \},?$', block, re.M | re.S)
    assert len(sections) == block.count("pages: ["), "a SECTIONS entry this parser doesn't understand"
    return {sec: re.findall(r'\{ id: "(\w+)"', pages) for sec, pages in sections}


def test_server_sections_match_the_navigation(client):
    """The server serves index.html only for sections it knows, so a section missing there 404s on refresh (the
    Guess section once did). app.js and middleware.APP_SECTIONS are two copies of one list: keep them equal."""
    sections = nav_sections()
    assert set(sections) == middleware.APP_SECTIONS
    for sec, pages in sections.items():
        assert pages, sec
        for page in pages:
            r = client.get(f"/{sec}/{page}")
            assert r.status_code == 200, f"/{sec}/{page}"
            assert r.headers["content-type"].startswith("text/html"), f"/{sec}/{page}"
    assert client.get("/not-a-section/page").status_code == 404


# ---------- JavaScript unit tests ----------
def test_javascript_unit_tests():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js isn't installed; run `node --test tests/frontend/` where it is")
    r = subprocess.run([node, "--test", "tests/frontend/*.test.mjs"], capture_output=True, text=True, timeout=300,
                       cwd=ROOT)
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
