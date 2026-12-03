"""Read-only SQLite and encrypted-field checks for native StockHawk backups."""
from contextlib import closing
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import sqlite3
import tarfile
import tempfile

from cryptography.fernet import InvalidToken

from .crypto import make_fernet
from .i18n import T

_FIELDS = {
    "credentials": ("app_key_enc", "app_secret_enc", "consumer_key_enc", "pending_ck_enc"),
    "notify": ("telegram_token_enc", "webhook_url_enc", "webhook_secret_enc"),
    "users": ("totp_secret_enc",),
}


def _is_database(name):
    return name == "app.db" or re.fullmatch(r"backup-[A-Za-z0-9._-]+\.db", name) is not None


def _choose_database(names):
    primary = [name for name in names if name.name == "app.db"]
    chosen = primary or list(names)
    if len(chosen) != 1:
        raise ValueError(T("备份中必须有一个可识别的 SQLite 数据库。"))
    return chosen[0]


def _safe_archive(path, target):
    with tarfile.open(path, "r:gz") as archive:
        entries = {}
        for member in archive:
            name = PurePosixPath(member.name)
            if name.is_absolute() or ".." in name.parts or not (member.isfile() or member.isdir()):
                raise ValueError(T("备份包含不安全的路径或文件类型。"))
            if member.isfile():
                if name in entries:
                    raise ValueError(T("备份包中存在重复的文件名。"))
                entries[name] = member
        database = _choose_database([name for name in entries if _is_database(name.name)])
        selected = {database: "app.db"}
        wal = database.with_name(database.name + "-wal")
        if wal in entries:
            selected[wal] = "app.db-wal"
        env = next((name for name in (PurePosixPath(".env"), database.parent / ".env") if name in entries), None)
        if env:
            selected[env] = ".env"
        for name, filename in selected.items():
            with archive.extractfile(entries[name]) as source, (target / filename).open("wb") as destination:
                shutil.copyfileobj(source, destination)


def _copy_directory(path, target):
    candidates = [file for file in path.glob("*.db") if file.is_file() and not file.is_symlink() and _is_database(file.name)]
    data = path / "data"
    if not candidates and data.is_dir() and not data.is_symlink():
        candidates = [file for file in data.glob("*.db")
                      if file.is_file() and not file.is_symlink() and _is_database(file.name)]
    database = _choose_database(candidates)
    shutil.copyfile(database, target / "app.db")
    wal = database.with_name(database.name + "-wal")
    if wal.is_file() and not wal.is_symlink():
        shutil.copyfile(wal, target / "app.db-wal")
    env = path / ".env"
    if env.is_file() and not env.is_symlink():
        shutil.copyfile(env, target / ".env")


def _secret(path):
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            name, separator, value = line.strip().removeprefix("export ").partition("=")
            if separator and name.strip() == "SECRET_KEY":
                parts = shlex.split(value, comments=True)
                if parts and parts[0]:
                    return parts[0]
    return os.environ.get("SECRET_KEY", "")


def _check_encrypted(db, cipher):
    valid = True
    for table, wanted in _FIELDS.items():
        columns = {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
        if not columns:
            print(T("{0}：缺少数据表", table))
            valid = False
            continue
        fields = [field for field in wanted if field in columns]
        count = invalid = 0
        if fields:
            projection = ", ".join(f'"{field}"' for field in fields)
            for row in db.execute(f'SELECT {projection} FROM "{table}"'):
                for value in row:
                    if not value:
                        continue
                    count += 1
                    try:
                        cipher.decrypt(value.encode("ascii")).decode("utf-8")
                    except (InvalidToken, ValueError, TypeError, AttributeError):
                        invalid += 1
        print(T("{0}：已核对 {1} 个密文字段，{2} 个无法解密", table, count, invalid))
        valid &= not invalid
    return valid


def verify_backup(source):
    path = Path(source)
    try:
        with tempfile.TemporaryDirectory(prefix="stockhawk-backup-check-") as directory:
            target = Path(directory)
            if path.is_dir():
                _copy_directory(path, target)
            elif path.is_file() and path.name.endswith((".tgz", ".tar.gz")):
                _safe_archive(path, target)
            else:
                raise ValueError(T("请传入备份目录或 .tar.gz / .tgz 压缩包。"))
            for file in target.iterdir():
                file.chmod(0o400)
            secret = _secret(target / ".env")
            if len(secret) < 32:
                raise ValueError(T("备份中没有可用的 SECRET_KEY。"))
            database = (target / "app.db").as_uri() + "?mode=ro"
            with closing(sqlite3.connect(database, uri=True)) as db:
                db.execute("PRAGMA query_only=ON")
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    print(T("SQLite 完整性检查失败。"))
                    return 1
                print(T("SQLite 完整性检查通过。"))
                return 0 if _check_encrypted(db, make_fernet(secret)) else 1
    except ValueError as exc:
        # Only display messages authored by this verifier. Environment parse errors carry no secret text.
        if not exc.args or exc.args[0] in ("No closing quotation", "No escaped character"):
            print(T("无法解析备份中的环境配置。"))
        else:
            print(str(exc))
    except (OSError, sqlite3.Error, tarfile.TarError) as exc:
        print(T("无法读取备份：{0}", type(exc).__name__))
    return 1
