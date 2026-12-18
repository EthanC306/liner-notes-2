"""Application settings, read once from the environment (and the repo's .env file outside tests).

Every security-relevant knob lives here, is validated at import time (a bad value stops the app instead of
silently falling back), and is documented in .env.example. Modules read the shared `settings` object at call
time, so tests can adjust a value with `monkeypatch.setattr(settings, "...", ...)`.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"

# Tests must be hermetic: never pick up a developer's real keys from .env. Everywhere else, real environment
# variables (e.g. from Docker Compose) win over the file.
if os.getenv("APP_ENV", "").strip().lower() != "test":
    load_dotenv(ROOT / ".env")

# The two shared demo profiles. Anyone can open them, so they are read-only (see sessions.writable_profile).
DEMO_LISTENER, DEMO_FRIEND = "listener", "friend"  # values of Profile.demo_role
# Before sessions existed, the demo profiles' login keys were these public strings (used by the 0002 migration).
LEGACY_DEMO_KEYS = {"demo-listener": DEMO_LISTENER, "demo-friend": DEMO_FRIEND}

ENVIRONMENTS = ("production", "development", "test")


class ConfigError(ValueError):
    """An environment variable has a value the app refuses to start with."""


def _raw(name: str) -> str | None:
    value = os.getenv(name)
    return value.strip() if value is not None and value.strip() else None


def _str(name: str, default: str | None = None) -> str | None:
    return _raw(name) or default


def _database_url(url: str) -> str:
    """Hosts like Render, Heroku and Neon hand out postgres:// or postgresql:// URLs. SQLAlchemy reads those as the
    psycopg2 driver, which isn't installed (we ship psycopg 3), so point them at psycopg. Other URLs pass through."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def _database_warning(env: str, url: str) -> str | None:
    """Production on a SQLite file on a disk that is wiped on every deploy loses every account and upload, quietly
    (how accounts kept vanishing on Render: no DATABASE_URL, so the image's SQLite default was used). Render sets
    RENDER on its services, and its filesystem is ephemeral, so that counts as an ephemeral disk; EPHEMERAL_DISK=1
    says the same anywhere else, and EPHEMERAL_DISK=0 is the opt-out for a real Render Disk mounted at /data.
    This warns rather than refusing to start: a refusal would take a running site down on a config slip."""
    ephemeral = _bool("EPHEMERAL_DISK", _raw("RENDER") is not None)
    if env != "production" or not ephemeral or not url.startswith("sqlite"):
        return None
    return ("DATABASE_URL is SQLite on an ephemeral disk: every account and upload will be lost on the next "
            "deploy or restart. Set DATABASE_URL to a Postgres database, or, if the database is on a persistent "
            "disk, set EPHEMERAL_DISK=0.")


def _bool(name: str, default: bool) -> bool:
    value = _raw(name)
    if value is None:
        return default
    if value.lower() in ("1", "true", "yes", "on"):
        return True
    if value.lower() in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false, not {value!r}")


def _int(name: str, default: int, *, lo: int, hi: int) -> int:
    value = _raw(name)
    if value is None:
        return default
    try:
        number = int(value)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, not {value!r}") from None
    if not lo <= number <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}, not {number}")
    return number


def _choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    value = (_raw(name) or default).lower()
    if value not in choices:
        raise ConfigError(f"{name} must be one of {', '.join(choices)}, not {value!r}")
    return value


def _hosts(name: str) -> tuple[str, ...]:
    return tuple(h.strip().lower() for h in (_raw(name) or "").split(",") if h.strip())


MIB = 1024 * 1024


@dataclass(slots=True)
class Settings:
    env: str
    database_url: str
    public_url: str | None  # e.g. https://linernotes.example.com; the only base used for emailed links in production
    allowed_hosts: tuple[str, ...]  # Host headers the app answers to; ("*",) = any

    # Sessions (opaque 256-bit tokens in an HttpOnly cookie; only their SHA-256 digests are stored).
    session_idle_days: int  # an account session unused this long expires
    session_max_days: int  # an account session never lives longer than this, however active
    guest_session_idle_days: int  # guests can't log back in, so they get a longer idle window and no hard cap
    demo_session_hours: int

    # Login throttling (per email address, shared by every server process because it lives in the database).
    login_max_failures: int  # failures allowed before the address is locked
    login_lockout_seconds: int  # first lock; doubles with every further failure
    login_lockout_max_seconds: int

    rate_limits_enabled: bool  # per-IP / per-profile request limits (in-memory, per process)
    password_hash_concurrency: int  # Argon2id uses 64 MiB per hash; this caps the memory it can take at once

    # Uploads. Raw files stay in memory and are never written to disk, so every size here is bounded.
    max_upload_bytes: int  # whole request
    max_upload_files: int
    max_json_bytes: int  # one JSON file (after unzipping)
    max_total_json_bytes: int  # all JSON in one upload (after unzipping)
    max_zip_entries: int
    max_plays_per_upload: int
    max_playlist_tracks: int
    max_concurrent_uploads: int  # uploads parsed at once per process; each can hold a few hundred MB while parsing

    # Outgoing mail (password reset links).
    mail_backend: str  # smtp | console (development: print the link) | memory (tests) | disabled
    smtp_host: str | None
    smtp_port: int
    smtp_security: str  # starttls | ssl | none
    smtp_username: str | None
    smtp_password: str | None
    smtp_from: str | None

    # Spotify (quick setup and "log in with Spotify"). spotify_fake swaps the Web API for built-in sample data.
    spotify_client_id: str | None
    spotify_client_secret: str | None
    spotify_redirect_uri: str | None  # must match the Spotify dashboard exactly; derived from the request if unset
    spotify_fake: bool

    # CLAUDE_LOCAL=1: answer AI requests with the Claude Code CLI's own login. One person's machine only.
    claude_local: bool

    # Enrichment (all outgoing metadata lookups).
    lastfm_api_key: str | None
    musicbrainz_enabled: bool
    enrichment_enabled: bool

    # Background maintenance: purges expired sessions, OAuth states and login-throttle rows.
    maintenance_enabled: bool
    maintenance_interval_seconds: int
    guest_retention_enabled: bool  # delete guest data nobody can reach anymore (all of its sessions expired)

    hsts_max_age: int  # sent only on HTTPS responses
    sqlite_backup_before_migrate: bool
    # Why the database is likely to vanish (production on SQLite on a disk that is wiped), or None. Logged as an
    # ERROR at startup and shown by /readyz; see _database_warning.
    database_warning: str | None

    @property
    def spotify_configured(self) -> bool:
        return self.spotify_fake or bool(self.spotify_client_id and self.spotify_client_secret)

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def is_test(self) -> bool:
        return self.env == "test"

    @property
    def https_only(self) -> bool:
        """Production with an https PUBLIC_URL: browsers only ever reach the site over HTTPS, so every response is
        treated as an HTTPS response (Secure __Host- cookies, HSTS) whatever scheme the proxy reports. A proxy whose
        X-Forwarded-Proto isn't trusted, or isn't sent, then can't quietly downgrade either."""
        return self.is_production and bool(self.public_url) and self.public_url.startswith("https://")

    @property
    def public_origin(self) -> str | None:
        if not self.public_url:
            return None
        parts = urlsplit(self.public_url)
        return f"{parts.scheme}://{parts.netloc}".lower()


def load_settings() -> Settings:
    env = _choice("APP_ENV", "development", ENVIRONMENTS)
    test = env == "test"

    public_url = _str("PUBLIC_URL")
    if public_url:
        parts = urlsplit(public_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ConfigError(f"PUBLIC_URL must look like https://example.com, not {public_url!r}")
        if env == "production" and parts.scheme != "https" and parts.hostname not in ("localhost", "127.0.0.1"):
            raise ConfigError("PUBLIC_URL must use https in production")
        public_url = public_url.rstrip("/")
    elif env == "production":
        # Password-reset links, the Spotify redirect and the CSRF origin check all need the site's real address,
        # and in production it is never taken from the request's Host header (which the client controls).
        raise ConfigError("PUBLIC_URL is required in production, e.g. PUBLIC_URL=https://linernotes.example.com")

    allowed = _hosts("ALLOWED_HOSTS")
    if not allowed and public_url:
        # Answer to the public name, plus loopback for the container health check.
        allowed = (urlsplit(public_url).hostname or "", "localhost", "127.0.0.1")
    if not allowed:
        allowed = ("*",)

    smtp_host = _str("SMTP_HOST")
    default_backend = "smtp" if smtp_host else {"test": "memory", "development": "console"}.get(env, "disabled")
    mail_backend = _choice("MAIL_BACKEND", default_backend, ("smtp", "console", "memory", "disabled"))
    if mail_backend == "smtp" and not (smtp_host and _str("SMTP_FROM")):
        raise ConfigError("MAIL_BACKEND=smtp needs SMTP_HOST and SMTP_FROM")
    if mail_backend == "console" and env == "production":
        raise ConfigError("MAIL_BACKEND=console would write password reset links to the log; not allowed in production")
    if mail_backend == "memory" and env == "production":
        raise ConfigError("MAIL_BACKEND=memory keeps reset emails inside the server process (it's for tests); "
                          "use smtp, or disabled")
    smtp_security = _choice("SMTP_SECURITY", "starttls", ("starttls", "ssl", "none"))
    if (mail_backend == "smtp" and smtp_security == "none" and env == "production"
            and smtp_host not in ("localhost", "127.0.0.1", "::1")):
        # Reset links are credentials, and SMTP_PASSWORD would cross the network in the clear too.
        raise ConfigError("SMTP_SECURITY=none is only allowed for a mail relay on this machine (SMTP_HOST=localhost). "
                          "Use starttls or ssl.")

    spotify_redirect_uri = _str("SPOTIFY_REDIRECT_URI")
    if spotify_redirect_uri:
        parts = urlsplit(spotify_redirect_uri)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ConfigError(f"SPOTIFY_REDIRECT_URI must be a full URL, not {spotify_redirect_uri!r}")
        if env == "production" and parts.scheme != "https":
            raise ConfigError("SPOTIFY_REDIRECT_URI must use https in production")
    spotify_fake = _bool("SPOTIFY_FAKE", False)
    if spotify_fake and env == "production":
        # Every fake login is the same made-up Spotify user, so whoever clicks "log in with Spotify" would get
        # the account of whoever clicked first.
        raise ConfigError("SPOTIFY_FAKE serves made-up Spotify logins; it is not allowed in production")
    claude_local = _bool("CLAUDE_LOCAL", False)
    if claude_local and env == "production":
        raise ConfigError("CLAUDE_LOCAL uses one person's Claude Code login; it can't back a production server. "
                          "Set ANTHROPIC_API_KEY instead.")

    default_db = f"sqlite:///{BACKEND / 'linernotes.db'}"
    database_url = _database_url(_str("DATABASE_URL", default_db))
    return Settings(
        env=env,
        database_url=database_url,
        public_url=public_url,
        allowed_hosts=allowed,
        session_idle_days=_int("SESSION_IDLE_DAYS", 30, lo=1, hi=365),
        session_max_days=_int("SESSION_MAX_DAYS", 180, lo=1, hi=730),
        guest_session_idle_days=_int("GUEST_SESSION_IDLE_DAYS", 90, lo=1, hi=730),
        demo_session_hours=_int("DEMO_SESSION_HOURS", 12, lo=1, hi=24 * 30),
        login_max_failures=_int("LOGIN_MAX_FAILURES", 10, lo=3, hi=100),
        login_lockout_seconds=_int("LOGIN_LOCKOUT_SECONDS", 60, lo=1, hi=3600),
        login_lockout_max_seconds=_int("LOGIN_LOCKOUT_MAX_SECONDS", 15 * 60, lo=1, hi=24 * 3600),
        rate_limits_enabled=_bool("RATE_LIMITS_ENABLED", True),
        password_hash_concurrency=_int("PASSWORD_HASH_CONCURRENCY", 4, lo=1, hi=64),
        max_upload_bytes=_int("MAX_UPLOAD_MB", 110, lo=1, hi=4096) * MIB,
        max_upload_files=_int("MAX_UPLOAD_FILES", 64, lo=1, hi=1000),
        max_json_bytes=_int("MAX_JSON_MB", 24, lo=1, hi=1024) * MIB,
        max_total_json_bytes=_int("MAX_TOTAL_JSON_MB", 160, lo=1, hi=8192) * MIB,
        max_zip_entries=_int("MAX_ZIP_ENTRIES", 10_000, lo=1, hi=1_000_000),
        max_plays_per_upload=_int("MAX_PLAYS_PER_UPLOAD", 1_000_000, lo=1, hi=50_000_000),
        max_playlist_tracks=_int("MAX_PLAYLIST_TRACKS", 200_000, lo=1, hi=10_000_000),
        max_concurrent_uploads=_int("MAX_CONCURRENT_UPLOADS", 1, lo=1, hi=64),
        spotify_client_id=_str("SPOTIFY_CLIENT_ID"),
        spotify_client_secret=_str("SPOTIFY_CLIENT_SECRET"),
        spotify_redirect_uri=spotify_redirect_uri,
        spotify_fake=spotify_fake,
        claude_local=claude_local,
        mail_backend=mail_backend,
        smtp_host=smtp_host,
        smtp_port=_int("SMTP_PORT", 587, lo=1, hi=65535),
        smtp_security=smtp_security,
        smtp_username=_str("SMTP_USERNAME"),
        smtp_password=_str("SMTP_PASSWORD"),
        smtp_from=_str("SMTP_FROM"),
        lastfm_api_key=None if test else _str("LASTFM_API_KEY"),
        musicbrainz_enabled=_bool("MUSICBRAINZ_ENABLED", not test),
        enrichment_enabled=_bool("ENRICHMENT_ENABLED", not test),
        maintenance_enabled=_bool("MAINTENANCE_ENABLED", not test),
        maintenance_interval_seconds=_int("MAINTENANCE_INTERVAL_SECONDS", 15 * 60, lo=10, hi=24 * 3600),
        guest_retention_enabled=_bool("GUEST_RETENTION_ENABLED", True),
        hsts_max_age=_int("HSTS_MAX_AGE", 63_072_000, lo=0, hi=63_072_000),  # two years, the preload minimum
        sqlite_backup_before_migrate=_bool("SQLITE_BACKUP_BEFORE_MIGRATE", not test),
        database_warning=_database_warning(env, database_url),
    )


settings = load_settings()
