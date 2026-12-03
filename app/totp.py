"""Owner TOTP and single-use recovery codes, independent of the OVH account."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from urllib.parse import quote, urlencode

from sqlalchemy import update

from .models import User
from .security import dec

ISSUER = "StockHawk"
PERIOD = 30
CHALLENGE_TTL = 300
RECOVERY_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def now():
    return int(time.time())


def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii")


def uri(username, secret):
    return f"otpauth://totp/{ISSUER}:{quote(username, safe='')}?" + urlencode({"secret": secret, "issuer": ISSUER})


def code(secret, step):
    key = base64.b32decode(secret)
    digest = hmac.digest(key, step.to_bytes(8, "big"), "sha1")
    offset = digest[-1] & 15
    return f"{(int.from_bytes(digest[offset:offset + 4], 'big') & 0x7FFF_FFFF) % 1_000_000:06d}"


def matching_step(secret, text, current):
    if not secret or not re.fullmatch(r"[0-9]{6}", text):
        return None
    step = current // PERIOD
    try:
        for candidate in (step, step - 1, step + 1):
            if candidate >= 0 and hmac.compare_digest(code(secret, candidate), text):
                return candidate
    except ValueError:
        return None
    return None


def recovery_hash(text):
    return hashlib.sha256(text.replace("-", "").upper().encode()).hexdigest()


def recovery_codes():
    values = set()
    while len(values) < 8:
        token = "".join(secrets.choice(RECOVERY_CHARS) for _ in range(8))
        values.add(token[:4] + "-" + token[4:])
    return sorted(values)


def consume(db, user, text, current):
    """Atomically accept a fresh time step or consume precisely one recovery hash."""
    scope = (User.id == user.id, User.totp_secret_enc == user.totp_secret_enc,
             User.session_epoch == user.session_epoch, User.is_active.is_(True))
    step = matching_step(dec(user.totp_secret_enc), text, current)
    if step is not None:
        result = db.execute(update(User).where(*scope, User.totp_last_step < step).values(totp_last_step=step))
        return bool(result.rowcount)
    if not re.fullmatch(r"[A-Z2-7]{4}-?[A-Z2-7]{4}", text.upper()):
        return False
    prior = user.totp_recovery_hashes
    try:
        hashes = json.loads(prior)
    except (ValueError, TypeError):
        return False
    if not isinstance(hashes, list):
        return False
    target = recovery_hash(text)
    for index, stored in enumerate(hashes):
        if isinstance(stored, str) and hmac.compare_digest(stored, target):
            updated = json.dumps(hashes[:index] + hashes[index + 1:])
            result = db.execute(update(User).where(*scope, User.totp_recovery_hashes == prior)
                                .values(totp_recovery_hashes=updated))
            return bool(result.rowcount)
    return False
