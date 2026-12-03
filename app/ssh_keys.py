"""User-scoped vault for SSH public keys. Private keys are never accepted."""
import base64
import hashlib

from sqlalchemy import func, insert, literal, select

from .models import UserSshKey, utcnow

KEY_LIMIT = 20
KEY_TYPES = {"ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384",
             "ecdsa-sha2-nistp521", "sk-ssh-ed25519@openssh.com"}


def parse_openssh_pubkey(raw: str) -> tuple[str, str, str]:
    if not isinstance(raw, str) or len(raw) > 8192 or "\r" in raw or "\n" in raw:
        raise ValueError("Invalid OpenSSH public key")
    parts = raw.strip().split(maxsplit=2)
    if len(parts) < 2 or parts[0] not in KEY_TYPES:
        raise ValueError("Unsupported OpenSSH public key type")
    algorithm = parts[0].encode("ascii")
    payload = base64.b64decode(parts[1], validate=True)
    prefix = len(algorithm).to_bytes(4, "big") + algorithm
    if not payload.startswith(prefix) or len(payload) <= len(prefix):
        raise ValueError("OpenSSH public key type does not match its content")
    digest = base64.b64encode(hashlib.sha256(payload).digest()).decode("ascii").rstrip("=")
    encoded = base64.b64encode(payload).decode("ascii")
    return f"{parts[0]} {encoded}", parts[0], f"SHA256:{digest}"


def store(db, user_id, label, public_key, key_type, fingerprint):
    table = UserSshKey.__table__
    count = select(func.count()).select_from(table).where(table.c.user_id == user_id).scalar_subquery()
    row = select(literal(user_id), literal(label), literal(key_type), literal(fingerprint),
                 literal(public_key), literal(utcnow())).where(count < KEY_LIMIT)
    statement = insert(table).from_select(
        ["user_id", "label", "key_type", "fingerprint", "public_key", "created_at"], row)
    return bool(db.execute(statement).rowcount)


def read(db, user_id, accounts=()):
    stored = db.scalars(select(UserSshKey).where(UserSshKey.user_id == user_id).order_by(UserSshKey.id))
    items = [{"id": key.id, "label": key.label, "public_key": key.public_key,
              "fingerprint": key.fingerprint, "type": key.key_type} for key in stored]
    seen = {key["fingerprint"] for key in items}
    for endpoint, provider_keys in accounts:
        for entry in provider_keys:
            try:
                key, kind, fingerprint = parse_openssh_pubkey(entry.get("key"))
            except (ValueError, AttributeError):
                continue
            if fingerprint not in seen:
                seen.add(fingerprint)
                items.append({"label": entry.get("keyName") or fingerprint, "public_key": key,
                              "fingerprint": fingerprint, "type": kind, "endpoint": endpoint})
    return items
