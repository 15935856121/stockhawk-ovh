"""The shared key derivation used by runtime encryption and offline backup verification."""
import base64
import hashlib

from cryptography.fernet import Fernet


def make_fernet(secret):
    key = hashlib.sha256(("fernet:" + secret).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))
