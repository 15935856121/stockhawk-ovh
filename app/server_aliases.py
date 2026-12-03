"""Panel-only names scoped to the owner and the OVH service."""
import hashlib

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert

from .models import AppSetting, ServerAlias, utcnow

SCOPE = ["user_id", "endpoint", "service_name"]


def key(user_id, endpoint, name):
    digest = hashlib.sha256(f"{user_id}:{endpoint}:{name}".encode()).hexdigest()
    return "alias:" + digest[:58]


def read(db, user_id, endpoint, names):
    """Resolve names and backfill old keys in the caller's transaction."""
    names = set(names)
    if not names:
        return {}
    owned = (ServerAlias.user_id == user_id, ServerAlias.endpoint == endpoint)
    rows = db.scalars(select(ServerAlias).where(*owned, ServerAlias.service_name.in_(names)))
    aliases = {row.service_name: row.alias for row in rows}
    wanted = {key(user_id, endpoint, name): name for name in names - aliases.keys()}
    legacy = list(db.scalars(select(AppSetting).where(AppSetting.key.in_(wanted)))) if wanted else []
    for entry in legacy:
        name = wanted[entry.key]
        result = db.execute(insert(ServerAlias).values(
            user_id=user_id, endpoint=endpoint, service_name=name, alias=entry.value, updated_at=utcnow()
        ).on_conflict_do_nothing(index_elements=SCOPE))
        aliases[name] = entry.value if result.rowcount else db.scalar(
            select(ServerAlias.alias).where(*owned, ServerAlias.service_name == name))
        db.delete(entry)
    return {name: alias for name, alias in aliases.items() if alias}


def save(db, user_id, endpoint, name, alias):
    if alias:
        statement = insert(ServerAlias).values(user_id=user_id, endpoint=endpoint, service_name=name,
                                              alias=alias, updated_at=utcnow())
        db.execute(statement.on_conflict_do_update(index_elements=SCOPE, set_={
            "alias": statement.excluded.alias, "updated_at": statement.excluded.updated_at,
        }))
    else:
        db.execute(delete(ServerAlias).where(ServerAlias.user_id == user_id, ServerAlias.endpoint == endpoint,
                                             ServerAlias.service_name == name))
    db.execute(delete(AppSetting).where(AppSetting.key == key(user_id, endpoint, name)))
