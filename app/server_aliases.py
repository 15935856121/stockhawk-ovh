"""Panel-only names scoped to the owner and the OVH service."""
import hashlib

from sqlalchemy import select

from .models import AppSetting


def key(user_id, endpoint, name):
    digest = hashlib.sha256(f"{user_id}:{endpoint}:{name}".encode()).hexdigest()
    return "alias:" + digest[:58]


def read(db, user_id, endpoint, names):
    wanted = {key(user_id, endpoint, name): name for name in names}
    if not wanted:
        return {}
    return {wanted[entry.key]: entry.value for entry in db.scalars(select(AppSetting).where(AppSetting.key.in_(wanted)))
            if entry.value}
