"""Outgoing email: password-reset links.

Backends (MAIL_BACKEND, see config.py):
* smtp     - real delivery over TLS (STARTTLS or implicit TLS, certificate verified). The default when SMTP_HOST is set.
* console  - development only: print the link so it can be copied from the terminal. Refused in production,
             because a reset link in a log is a working credential for whoever can read the log.
* memory   - tests: messages are appended to `outbox`.
* disabled - production without SMTP: nothing is sent, and the log says so without including the link.

SMTP sends run on a small background pool, so a slow mail server can't stall a request, and the time
/api/auth/forgot takes can't reveal whether the address has an account.
"""
from __future__ import annotations

import logging
import smtplib
import ssl
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage

from config import settings

log = logging.getLogger("linernotes.mail")

outbox: list[EmailMessage] = []  # the memory backend's "sent" folder
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mailer")


def mask_email(email: str) -> str:
    """"ann@example.com" -> "a**@example.com": enough to recognize in a log, not enough to harvest."""
    local, _, domain = email.partition("@")
    return f"{local[:1]}{'*' * max(len(local) - 1, 2)}@{domain}"


def _reset_message(to: str, link: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = "Reset your Liner Notes password"
    msg["From"] = settings.smtp_from or "Liner Notes <no-reply@localhost>"
    # The account's address, checked by validation.valid_email at signup (no whitespace, so no header injection;
    # EmailMessage also refuses CR/LF).
    msg["To"] = to
    msg.set_content(
        "Someone (hopefully you) asked to reset the password for your Liner Notes account.\n\n"
        f"Choose a new password here:\n{link}\n\n"
        "The link works once and expires in one hour. If you didn't ask for this, ignore this email: "
        "your password hasn't changed.\n")
    return msg


def send_password_reset(to: str, link: str) -> None:
    backend = settings.mail_backend
    if backend == "memory":
        outbox.append(_reset_message(to, link))
    elif backend == "console":
        print(f"[liner notes, development only] Password reset link for {to}: {link}", flush=True)
    elif backend == "smtp":
        _pool.submit(_deliver, _reset_message(to, link))
    else:
        log.warning("A password reset was requested for %s, but email isn't set up (SMTP_HOST), so no link was sent.",
                    mask_email(to))


def _deliver(msg: EmailMessage) -> None:
    context = ssl.create_default_context()  # verifies the server certificate and host name
    try:
        if settings.smtp_security == "ssl":
            server = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=20, context=context)
        else:
            server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20)
        with server:
            if settings.smtp_security == "starttls":
                server.starttls(context=context)
            if settings.smtp_username:
                server.login(settings.smtp_username, settings.smtp_password or "")
            server.send_message(msg)
        log.info("Sent a password reset email to %s", mask_email(msg["To"]))
    except (OSError, smtplib.SMTPException):
        log.exception("Couldn't send a password reset email to %s", mask_email(msg["To"]))
