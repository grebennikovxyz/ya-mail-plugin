import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import stat
import sys
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from typing import Literal
from uuid import uuid4

from platformdirs import user_data_path

DATA = user_data_path("YaMailPlugin", "Grebennikov")
SERVICE = "org.grebennikov.ya-mail"
Mode = Literal["read", "organize", "send"]
MODES = ("read", "organize", "send")


class Problem(ValueError):
    """An actionable message that is safe to show in chat."""


def address(value: str) -> str:
    value = value.strip()
    if len(value) > 254 or not re.fullmatch(
        r"[A-Za-z0-9_+%=-]+(?:\.[A-Za-z0-9_+%=-]+)*@(?:[A-Za-z0-9-]+\.)+[A-Za-z0-9-]+",
        value,
    ):
        raise Problem("Укажите полный почтовый адрес без имени и угловых скобок.")
    return value


def _host(value):
    if not isinstance(value, str) or not value or len(value) > 253:
        raise Problem("Укажите имя почтового сервера.")
    value = value.strip()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    try:
        host = value.encode("idna").decode("ascii").lower()
    except UnicodeError:
        host = ""
    if len(host) > 253 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
        for part in host.split(".")
    ):
        raise Problem("Укажите имя сервера без протокола, пути и порта.")
    return host


def _port(value, security):
    if security not in ("tls", "starttls"):
        raise Problem("Выберите TLS или STARTTLS.")
    if isinstance(value, str) and re.fullmatch("[0-9]{1,5}", value):
        value = int(value)
    if type(value) is not int or not 1 <= value <= 65535:
        raise Problem("Укажите порт от 1 до 65535.")
    return value


@dataclass(frozen=True)
class ImapSettings:
    host: str
    port: int
    security: str
    login: str
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_security: str = "tls"

    @classmethod
    def parse(cls, settings, email, mode):
        if (
            not isinstance(settings, dict)
            or settings.keys() - cls.__annotations__.keys()
        ):
            raise Problem("Проверьте поля формы IMAP.")
        login = settings.get("login", "")
        if not isinstance(login, str) or len(login) > 254 or not login.isprintable():
            raise Problem("Проверьте логин почтового сервера.")
        security = settings.get("security", "tls")
        smtp = {}
        if mode == "send":
            if not settings.get("smtp_host"):
                raise Problem("Для отправки укажите сервер SMTP.")
            secure = settings.get("smtp_security", "tls")
            smtp = {
                "smtp_host": _host(settings["smtp_host"]),
                "smtp_port": _port(settings.get("smtp_port", 465), secure),
                "smtp_security": secure,
            }
        return cls(
            _host(settings.get("host")),
            _port(settings.get("port", 993), security),
            security,
            login.strip() or email,
            **smtp,
        )

    def identity(self):
        return hashlib.sha256(
            json.dumps([self.host, self.port, self.login]).encode()
        ).hexdigest()


@dataclass(frozen=True)
class Account:
    email: str
    mode: Mode
    password: str = field(repr=False)
    revision: str | None = field(default=None, repr=False, compare=False)
    settings: ImapSettings | None = field(default=None, repr=False)

    @property
    def login(self):
        if self.settings:
            return self.settings.login
        name, domain = self.email.split("@")
        return name if domain.lower() == "yandex.ru" else self.email


def vault():
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring as Backend
    elif sys.platform == "darwin":
        from keyring.backends.macOS import Keyring as Backend
    else:
        from keyring.backends.SecretService import Keyring as Backend
    return Backend()


@contextmanager
def database():
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        info = DATA.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise Problem(
                "Каталог данных Ya-Ma должен принадлежать пользователю службы."
            )
        if info.st_mode & 0o077:
            DATA.chmod(0o700)
    db = sqlite3.connect(DATA / "mail.sqlite3", timeout=35)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS mailbox_pairings(
                id TEXT PRIMARY KEY, email TEXT NOT NULL, expires INTEGER NOT NULL, private_key BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS imap_pairings(
                ticket TEXT PRIMARY KEY REFERENCES mailbox_pairings(id) ON DELETE CASCADE);
            CREATE TABLE IF NOT EXISTS pairing_claims(
                ticket TEXT PRIMARY KEY REFERENCES mailbox_pairings(id) ON DELETE CASCADE,
                owner TEXT NOT NULL, expires INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS retired_vault_keys(
                secret TEXT PRIMARY KEY, email TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS accounts(
                email TEXT PRIMARY KEY, mode TEXT NOT NULL, secret TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS imap_profiles(
                email TEXT PRIMARY KEY REFERENCES accounts(email) ON DELETE CASCADE,
                identity TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS release_checks(
                id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL DEFAULT 1,
                attempt INTEGER NOT NULL DEFAULT 0, success INTEGER, latest TEXT,
                failed INTEGER NOT NULL DEFAULT 0, notified TEXT);
            CREATE TABLE IF NOT EXISTS removal_counter(
                id INTEGER PRIMARY KEY CHECK(id=1), number INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS feeds(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, folder TEXT, name TEXT,
                validity INTEGER NOT NULL, position INTEGER NOT NULL, batch_end INTEGER, receipt TEXT,
                PRIMARY KEY(email, folder, name));
            CREATE TABLE IF NOT EXISTS revisions(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, folder TEXT,
                validity INTEGER, uid INTEGER, digest TEXT NOT NULL, message_id TEXT NOT NULL,
                result TEXT, PRIMARY KEY(email,folder,validity,uid));
            CREATE TABLE IF NOT EXISTS local_tags(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, flag TEXT COLLATE NOCASE,
                identity TEXT, PRIMARY KEY(email,flag,identity));
            CREATE TABLE IF NOT EXISTS sends(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, request TEXT, digest TEXT,
                message_id TEXT, result TEXT, PRIMARY KEY(email,request));
            CREATE TABLE IF NOT EXISTS labels(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, name TEXT,
                PRIMARY KEY(email,name));
            CREATE TABLE IF NOT EXISTS local_categories(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE,
                identity TEXT NOT NULL, category TEXT NOT NULL,
                PRIMARY KEY(email,identity));
            CREATE TABLE IF NOT EXISTS label_colors(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE,
                name TEXT, color TEXT NOT NULL, PRIMARY KEY(email,name));
            CREATE TABLE IF NOT EXISTS label_plans(
                id TEXT PRIMARY KEY, email TEXT REFERENCES accounts(email) ON DELETE CASCADE,
                expires INTEGER NOT NULL, payload TEXT NOT NULL,
                confirmed INTEGER NOT NULL DEFAULT 0, position INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS label_deltas(
                plan TEXT REFERENCES label_plans(id) ON DELETE CASCADE, folder TEXT,
                validity INTEGER, uid INTEGER, flag TEXT COLLATE NOCASE, added INTEGER NOT NULL,
                local INTEGER NOT NULL, state TEXT NOT NULL,
                PRIMARY KEY(plan,folder,validity,uid,flag));
            CREATE INDEX IF NOT EXISTS label_delta_state ON label_deltas(plan,state,folder,flag);
            CREATE TABLE IF NOT EXISTS writing_preferences(
                email TEXT PRIMARY KEY REFERENCES accounts(email) ON DELETE CASCADE,
                rules TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS thread_order(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, folder TEXT,
                validity INTEGER, uid INTEGER, stamp REAL NOT NULL, owner INTEGER NOT NULL,
                PRIMARY KEY(email,folder,validity,uid));
            CREATE TABLE IF NOT EXISTS thread_headers(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, folder TEXT,
                validity INTEGER, uid INTEGER, hashes TEXT NOT NULL,
                PRIMARY KEY(email,folder,validity,uid));
            CREATE TABLE IF NOT EXISTS mailbox_names(
                email TEXT PRIMARY KEY REFERENCES accounts(email) ON DELETE CASCADE, name TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS folder_rules(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, folder TEXT, delimiter TEXT,
                mode TEXT NOT NULL, PRIMARY KEY(email,folder));
            CREATE TABLE IF NOT EXISTS collectors(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, folder TEXT NOT NULL,
                validity INTEGER NOT NULL, source TEXT NOT NULL, sender TEXT, rules TEXT NOT NULL,
                template TEXT NOT NULL, revision TEXT NOT NULL, access_stamp TEXT,
                PRIMARY KEY(email,folder));
            CREATE TABLE IF NOT EXISTS feed_inventory(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, name TEXT, folder TEXT,
                from_start INTEGER NOT NULL, PRIMARY KEY(email,name,folder));
            CREATE TABLE IF NOT EXISTS routed_messages(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, digest TEXT, origin TEXT NOT NULL,
                PRIMARY KEY(email,digest));
            CREATE TABLE IF NOT EXISTS delivery_jobs(
                id TEXT PRIMARY KEY, email TEXT REFERENCES accounts(email) ON DELETE CASCADE,
                request TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL, due REAL,
                mime BLOB, preview TEXT NOT NULL, sources TEXT NOT NULL, draft_ref TEXT,
                result TEXT, started INTEGER NOT NULL DEFAULT 0, UNIQUE(email,request));
            CREATE TABLE IF NOT EXISTS send_reviews(
                job TEXT PRIMARY KEY REFERENCES delivery_jobs(id) ON DELETE CASCADE,
                expires INTEGER NOT NULL, revision TEXT NOT NULL, digest TEXT NOT NULL,
                ticket TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS draft_origins(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, ref TEXT PRIMARY KEY,
                sources TEXT NOT NULL, protected INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS draft_appends(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, message_id TEXT,
                digest TEXT NOT NULL, sources TEXT, ref TEXT, PRIMARY KEY(email,message_id));
            CREATE TABLE IF NOT EXISTS observed_uids(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, folder TEXT,
                validity INTEGER, uid INTEGER, observed REAL NOT NULL, PRIMARY KEY(email,folder,validity,uid));
            CREATE TABLE IF NOT EXISTS learning(
                email TEXT PRIMARY KEY REFERENCES accounts(email) ON DELETE CASCADE, mode TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS memory_exports(
                email TEXT PRIMARY KEY REFERENCES accounts(email) ON DELETE CASCADE);
            CREATE TABLE IF NOT EXISTS contact_evidence(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, ref TEXT, addr TEXT, name TEXT,
                folder TEXT NOT NULL, identity TEXT NOT NULL, stamp REAL NOT NULL, subject TEXT, sent INTEGER,
                PRIMARY KEY(email,ref,addr));
            CREATE TABLE IF NOT EXISTS contact_aliases(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, addr TEXT, alias TEXT,
                PRIMARY KEY(email,addr,alias));
            CREATE TABLE IF NOT EXISTS forgotten_contacts(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, addr TEXT, PRIMARY KEY(email,addr));
            CREATE TABLE IF NOT EXISTS contact_choices(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, addr TEXT, PRIMARY KEY(email,addr));
            CREATE TABLE IF NOT EXISTS sent_index(
                email TEXT REFERENCES accounts(email) ON DELETE CASCADE, folder TEXT, validity INTEGER,
                position INTEGER NOT NULL, PRIMARY KEY(email,folder,validity));
            CREATE TABLE IF NOT EXISTS mail_facts(
                id INTEGER PRIMARY KEY, email TEXT REFERENCES accounts(email) ON DELETE CASCADE,
                ref TEXT NOT NULL, category TEXT NOT NULL, fact TEXT NOT NULL, correspondent TEXT NOT NULL,
                date TEXT NOT NULL, revision INTEGER NOT NULL, quote TEXT NOT NULL, UNIQUE(email,ref,category,fact));
            CREATE TABLE IF NOT EXISTS fact_revisions(
                fact_id INTEGER REFERENCES mail_facts(id) ON DELETE CASCADE, revision INTEGER,
                ref TEXT NOT NULL, category TEXT NOT NULL, fact TEXT NOT NULL, correspondent TEXT NOT NULL,
                date TEXT NOT NULL, quote TEXT NOT NULL, PRIMARY KEY(fact_id,revision));
        """)
        from . import feeds

        feeds.ensure_schema(db)
        with db:
            yield db
    finally:
        db.close()


def profiles():
    with database() as db:
        return [
            {k: v for k, v in dict(r).items() if v is not None}
            for r in db.execute(
                """SELECT a.email,a.mode,n.name,
                    CASE WHEN i.email IS NOT NULL THEN 'imap' END AS provider,
                    CASE WHEN EXISTS(SELECT 1 FROM retired_vault_keys r WHERE r.email=a.email)
                    THEN 1 END AS cleanup_pending
                    FROM accounts a LEFT JOIN mailbox_names n ON a.email=n.email
                    LEFT JOIN imap_profiles i ON i.email=a.email ORDER BY a.email"""
            )
        ]


def retry_vault_cleanup(email=None):
    """Retry only retired system key IDs. A missing key is already clean."""
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        keys = list(
            db.execute(
                """SELECT secret FROM retired_vault_keys
                   WHERE (? IS NULL OR email=?) AND NOT EXISTS
                   (SELECT 1 FROM accounts a WHERE a.secret=retired_vault_keys.secret)""",
                (email, email),
            )
        )
        pending = 0
        for (key,) in keys:
            try:
                backend = vault()
                if backend.get_password(SERVICE, key) is not None:
                    backend.delete_password(SERVICE, key)
            except Exception:  # noqa: BLE001 - keyring plugins raise backend-specific errors
                # Backend failures may include secret material. Keep only the opaque ID.
                pending += 1
            else:
                db.execute("DELETE FROM retired_vault_keys WHERE secret=?", (key,))
        return pending


def check_identity(db, account):
    """Check before any login and again under the profile writer lock."""
    old = db.execute(
        "SELECT secret,identity FROM accounts LEFT JOIN imap_profiles USING(email) WHERE email=?",
        (account.email,),
    ).fetchone()
    identity = account.settings.identity() if account.settings else None
    if old and old["identity"] != identity:
        raise Problem(
            "Адрес уже подключён к другому серверу или логину. "
            "Сначала проверьте настройки. Смена ящика требует отдельного отключения."
        )
    return old


def save(account, *, local_store=False, ticket=None, claim=None):
    from . import local_vault

    record = [account.email, account.mode, account.password]
    identity = None
    if account.settings:
        record.append(asdict(account.settings))
        identity = account.settings.identity()
    value = json.dumps(record, ensure_ascii=False)
    use_file = local_store and sys.platform == "linux"
    backend = None if use_file else vault()
    key = local_vault.seal(value) if use_file else uuid4().hex
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if (
            ticket is not None
            and not db.execute(
                """DELETE FROM mailbox_pairings WHERE id=? AND email=? AND expires>unixepoch()
               AND EXISTS (SELECT 1 FROM pairing_claims WHERE ticket=mailbox_pairings.id
                           AND owner=? AND expires>unixepoch())""",
                (ticket, account.email, claim),
            ).rowcount
        ):
            raise Problem("Срок подключения истёк или код уже использован.")
        old = check_identity(db, account)
        retire = old is not None and not old["secret"].startswith("local:")
        if retire:
            db.execute(
                "INSERT OR IGNORE INTO retired_vault_keys VALUES(?,?)",
                (old["secret"], account.email),
            )
        if backend is not None:
            backend.set_password(SERVICE, key, value)
        try:
            db.execute(
                """INSERT INTO accounts VALUES (?,?,?) ON CONFLICT(email)
                       DO UPDATE SET mode=excluded.mode, secret=excluded.secret""",
                (account.email, account.mode, key),
            )
            if identity is not None:
                db.execute(
                    "INSERT OR IGNORE INTO imap_profiles VALUES (?,?)",
                    (account.email, identity),
                )
            db.commit()
        except Exception:
            if backend is not None:
                backend.delete_password(SERVICE, key)
            raise
    if retire:
        try:
            pending = retry_vault_cleanup(account.email)
        except (OSError, sqlite3.Error, Problem):
            pending = True
        if pending:
            return {
                "cleanup_pending": True,
                "warning": "Новый доступ сохранён. Удаление старой записи хранилища будет повторено при запуске Ya-Ma. Для повтора вручную выполните ya-mail cleanup-keys.",
            }
    return {}


def revision_of(key):
    # Headless Linux can store a sealed credential in place of the vault key.
    return hashlib.sha256(key.encode()).hexdigest()


def connection_id(account):
    with database() as db:
        row = db.execute(
            "SELECT secret FROM accounts WHERE email=?", (account.email,)
        ).fetchone()
    if not row or (
        account.revision is not None and revision_of(row[0]) != account.revision
    ):
        raise Problem("Подключение изменилось. Повторите поиск.")
    return revision_of(row[0])


def current(email, access: Mode = "read"):
    email = address(email).lower()
    with database() as db:
        db.execute("BEGIN")
        row = db.execute(
            "SELECT secret,identity FROM accounts LEFT JOIN imap_profiles USING(email) WHERE email=?",
            (email,),
        ).fetchone()
        data = None
        if row:
            from . import local_vault

            key = row["secret"]
            data = (
                local_vault.unseal(key)
                if key.startswith("local:")
                else vault().get_password(SERVICE, key)
            )
    if not data:
        raise Problem(
            "Подключите этот ящик на своём компьютере командой ya-mail connect."
        )
    saved_email, mode, password, *extra = json.loads(data)
    settings = ImapSettings.parse(extra[0], saved_email, mode) if extra else None
    if (settings.identity() if settings else None) != row["identity"]:
        raise Problem("Не удалось проверить настройки ящика. Повторите подключение.")
    account = Account(saved_email, mode, password, revision_of(key), settings)
    if (
        account.email != email
        or account.mode not in MODES
        or MODES.index(account.mode) < MODES.index(access)
    ):
        raise Problem(
            "Этот режим доступа не разрешает операцию. Режим выбирает владелец в мастере."
        )
    return account


def forget(email):
    email = address(email).lower()
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM mailbox_pairings WHERE email=? OR email=''", (email,))
        # Keep the opaque retry handle only. A later reconnect must not inherit
        # the previous installation's email or authorized pairing attempts.
        db.execute("UPDATE retired_vault_keys SET email='' WHERE email=?", (email,))
        row = db.execute(
            "SELECT secret FROM accounts WHERE email=?", (email,)
        ).fetchone()
        if row:
            from .knowledge import invalidate_files

            invalidate_files(email)
            db.execute("DELETE FROM accounts WHERE email=?", (email,))
            if (
                not row["secret"].startswith("local:")
                and vault().get_password(SERVICE, row["secret"]) is not None
            ):
                vault().delete_password(SERVICE, row["secret"])

    from .lazy_store import skill_path

    skill_path(email).unlink(missing_ok=True)
