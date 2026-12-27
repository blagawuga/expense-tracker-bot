"""Gmail login and email decoding, shared by the fetcher and the backfill."""

import imaplib
import os
import re
from email.header import decode_header
from email.utils import parsedate_to_datetime

IMAP_SERVER    = os.environ.get("IMAP_SERVER", "imap.gmail.com")
IMAP_PORT      = int(os.environ.get("IMAP_PORT", "993"))
EMAIL_ADDRESS  = os.environ.get("EMAIL_ADDRESS", "your_email@gmail.com")
EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD", "your_app_password")


def login() -> imaplib.IMAP4_SSL:
    mail = imaplib.IMAP4_SSL(IMAP_SERVER, IMAP_PORT)
    mail.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
    return mail


def decode_mime_words(s) -> str:
    if not s:
        return ""
    parts = []
    for part, charset in decode_header(s):
        if isinstance(part, bytes):
            parts.append(part.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(part)
    return " ".join(parts)


def _decode_payload(part) -> str:
    charset = part.get_content_charset() or "utf-8"
    return part.get_payload(decode=True).decode(charset, errors="replace")


def get_email_body(msg, strip_styles=True) -> str:
    """
    Extract the plain text body, falling back to HTML with its tags removed.

    The backfill passes strip_styles=False. Its stored fingerprints are hashes of
    bodies that still contain the CSS, so stripping it would re-import old emails.
    """
    if not msg.is_multipart():
        return _decode_payload(msg)

    for part in msg.walk():
        disposition = str(part.get("Content-Disposition", ""))
        if part.get_content_type() == "text/plain" and "attachment" not in disposition:
            return _decode_payload(part)

    for part in msg.walk():
        if part.get_content_type() == "text/html":
            html = _decode_payload(part)
            if strip_styles:
                html = re.sub(r"<style[^>]*>.*?</style>", " ", html, flags=re.DOTALL)
            text = re.sub(r"<[^>]+>", " ", html)
            return re.sub(r"\s+", " ", text).strip()
    return ""


def get_email_date(msg) -> str | None:
    """Date header as YYYY-MM-DD, or None if it is missing or malformed."""
    try:
        return parsedate_to_datetime(msg.get("Date", "")).strftime("%Y-%m-%d")
    except Exception:
        return None
