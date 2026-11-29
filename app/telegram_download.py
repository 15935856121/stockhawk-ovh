"""Signed links containing only the already-redacted Telegram export data."""
from urllib.parse import urlsplit

from itsdangerous import BadData, URLSafeTimedSerializer

from . import config
from .i18n import LANGS, get_lang, relang
from .telegram_message import ShareCard

MAX_AGE = 7 * 24 * 3600
MAX_TOKEN = 2048
_signer = URLSafeTimedSerializer(config.SECRET_KEY, salt="stockhawk-telegram-redacted-png")


def origin() -> str:
    url = config.TELEGRAM_DOWNLOAD_ORIGIN.rstrip("/")
    if not url or any(char.isspace() for char in url):
        return ""
    try:
        parts = urlsplit(url)
        if parts.path or parts.query or parts.fragment or parts.username or parts.password or not parts.hostname:
            return ""
        if parts.scheme == "https" or parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1"):
            return url
    except ValueError:
        pass
    return ""


def url_for(card: ShareCard) -> str:
    base = origin()
    if not base:
        return ""
    language = get_lang()
    fields = [[relang(label, language), relang(value, language)] for label, value in card.fields if value]
    token = _signer.dumps([language, relang(card.title, language), fields, card.sample])
    return f"{base}/telegram/share/{token}" if len(token) <= MAX_TOKEN else ""


def load(token: str):
    if not origin() or len(token) > MAX_TOKEN:
        return None
    try:
        language, title, fields, sample = _signer.loads(token, max_age=MAX_AGE)
        if language in LANGS:
            return ShareCard(title, tuple(tuple(row) for row in fields), sample), language
    except (BadData, ValueError, TypeError):
        pass
    return None
