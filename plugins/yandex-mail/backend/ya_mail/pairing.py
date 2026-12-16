"""One-use encrypted mailbox setup for a browser outside the Gateway network."""

import base64
import json
import re
import secrets
import sys
import time

from cryptography.exceptions import InvalidKey, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import accounts
from .accounts import MODES, Problem, address
from .transport import verify

FORM = "https://plugins.grebennikov.xyz/ya-ma"
DIRECT_FORM = FORM + "/connect/"
IMAP_FALLBACK = "https://grebennikovxyz.github.io/ya-mail-plugin/"
TTL = 600
CLAIM_TTL = 180


def encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def challenge(email, *, imap=False):
    email = address(email).lower() if email or not imap else ""
    now = int(time.time())
    with accounts.database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM mailbox_pairings WHERE expires <= ?", (now,))
        if db.execute("SELECT COUNT(*) FROM mailbox_pairings").fetchone()[0] >= 16:
            raise Problem("Слишком много открытых форм. Повторите через 10 минут.")
        ticket = secrets.token_hex(16)
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        private = key.private_bytes(
            serialization.Encoding.DER,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        db.execute(
            "INSERT INTO mailbox_pairings VALUES (?,?,?,?)",
            (ticket, email, now + TTL, private),
        )
        if imap:
            db.execute("INSERT INTO imap_pairings VALUES (?)", (ticket,))
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    context = encode(
        json.dumps(
            {
                "id": ticket,
                "email": email,
                "key": encode(public),
                "linux": sys.platform == "linux",
                **({"yandexPreset": True} if imap else {}),
            },
            separators=(",", ":"),
        ).encode()
    )
    if imap:
        # A legacy page cannot mistake an IMAP session for a Yandex session.
        context = "imap." + context
    return {
        "url": FORM + "#" + context,
        "fallback_url": (IMAP_FALLBACK if imap else DIRECT_FORM) + "#" + context,
        "account": email,
        "expires_in_seconds": TTL,
        "next_tool": "finish_mailbox_connection",
        "instructions": (
            "Откройте форму «Подключить IMAP». Если она не открылась, используйте резервную ссылку fallback_url. "
            "Для Яндекса введите пароль приложения. Для другого сервера снимите галочку «Использовать настройки Яндекса» "
            "и укажите сервер, логин и пароль ящика только в форме. Для отправки укажите также SMTP. "
            "Верните в личный чат только зашифрованный код YM2."
            if imap
            else "Откройте персональную ссылку. Если открылась карточка установки, используйте прямую ссылку fallback_url того же сеанса. Проверьте адрес ящика. Создайте в Яндекс ID пароль приложения типа «Почта» и введите его в форму. Верните в личный чат только полученный код YM1."
        ),
    }


def finish(envelope):
    match = re.fullmatch(
        r"YM([12])\.([0-9a-f]{32})\.([A-Za-z0-9_-]{512})(?:\.([A-Za-z0-9_-]{40,8192}))?",
        envelope,
    )
    if not match:
        raise Problem("Вставьте полный зашифрованный код YM1 или YM2 из формы.")
    version, ticket, ciphertext, body = match.groups()
    imap = version == "2"
    with accounts.database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM mailbox_pairings WHERE id=? AND expires>?",
            (ticket, int(time.time())),
        ).fetchone()
        if not row:
            raise Problem(
                "Срок подключения истёк или код уже использован. Запросите новую форму."
            )
        if imap != bool(body) or imap != bool(
            db.execute(
                "SELECT 1 FROM imap_pairings WHERE ticket=?", (ticket,)
            ).fetchone()
        ):
            raise Problem("Код не соответствует типу подключения.")
        claim = secrets.token_hex(16)
        # Do not hold the writer lock across provider calls. An interrupted process
        # loses its lease, and a late response cannot consume a subsequent attempt.
        claimed = db.execute(
            """INSERT INTO pairing_claims VALUES(?,?,unixepoch()+?)
               ON CONFLICT(ticket) DO UPDATE SET owner=excluded.owner, expires=excluded.expires
               WHERE pairing_claims.expires<=unixepoch()""",
            (ticket, claim, CLAIM_TTL),
        ).rowcount
        if not claimed:
            raise Problem("Проверка этого кода уже выполняется. Дождитесь результата.")
        try:
            key = serialization.load_der_private_key(row["private_key"], password=None)
            email = row["email"]
            label = (
                f"Ya-Ma/2:{ticket}" if imap else f"Ya-Ma/1:{ticket}:{email}"
            ).encode()
            clear = key.decrypt(
                base64.urlsafe_b64decode(ciphertext),
                padding.OAEP(
                    mgf=padding.MGF1(hashes.SHA256()),
                    algorithm=hashes.SHA256(),
                    label=label,
                ),
            )
            options = {}
            if imap:
                sealed = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
                clear = AESGCM(clear).decrypt(sealed[:12], sealed[12:], label)
                mode, password, local, entered, settings = json.loads(clear)
                if not isinstance(entered, str) or not isinstance(settings, dict):
                    raise ValueError
                entered = address(entered).lower()
                if email and email != entered:
                    raise ValueError
                if not email:
                    email = entered
                    db.execute(
                        "UPDATE mailbox_pairings SET email=? WHERE id=?",
                        (email, ticket),
                    )
                if settings != {"preset": "yandex"}:
                    if "preset" in settings:
                        raise ValueError
                    options["settings"] = settings
            else:
                mode, password, local = json.loads(clear)
            if (
                mode not in MODES
                or not isinstance(password, str)
                or type(local) is not bool
            ):
                raise ValueError
        except (ValueError, TypeError, InvalidKey, InvalidTag, RecursionError):
            raise Problem(
                "Код не соответствует этой форме. Откройте исходную ссылку."
            ) from None
    try:
        account = verify(email, password, mode, **options)
        details = accounts.save(account, local_store=local, ticket=ticket, claim=claim)
    except BaseException:
        with accounts.database() as db:
            db.execute(
                "DELETE FROM pairing_claims WHERE ticket=? AND owner=?", (ticket, claim)
            )
        raise
    return {"account": email, "mode": mode, "connected": True, **details}
