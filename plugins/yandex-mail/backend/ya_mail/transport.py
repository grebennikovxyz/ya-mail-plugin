import imaplib
import smtplib
import ssl
from contextlib import contextmanager

from imapclient import IMAPClient
from imapclient.exceptions import LoginError

from .accounts import (
    MODES,
    Account,
    ImapSettings,
    Problem,
    address,
    check_identity,
    database,
    save,
)


@contextmanager
def mailbox(account):
    cfg = account.settings
    starttls = cfg is not None and cfg.security == "starttls"
    context = ssl.create_default_context()
    try:
        with IMAPClient(
            cfg.host if cfg else "imap.yandex.ru",
            port=cfg.port if cfg else 993,
            ssl=not starttls,
            ssl_context=None if starttls else context,
            timeout=25,
        ) as client:
            if starttls:
                client.starttls(ssl_context=context)
            try:
                if cfg and (
                    not account.password.isascii()
                    or not account.login.isascii()
                    or any(c in account.login for c in ' (){%*"\\]')
                ):
                    client.plain_login(account.login, account.password)
                else:
                    client.login(account.login, account.password)
            except UnicodeError:
                raise Problem(
                    "Сервер IMAP не принял кодировку логина или пароля."
                ) from None
            yield client
    except LoginError:
        if cfg:
            raise Problem(
                "Сервер IMAP отклонил вход. Проверьте логин, пароль и разрешение на доступ по IMAP."
            ) from None
        raise Problem(
            "Яндекс отклонил вход по IMAP. Сверьте полный адрес ящика. "
            "В настройках https://mail.yandex.ru/#setup/client включите "
            "«С сервера imap.yandex.ru по протоколу IMAP» и «Пароли приложений и OAuth-токены», "
            "затем сохраните изменения. Используйте пароль приложения типа «Почта» из Яндекс ID этого ящика."
        ) from None
    except imaplib.IMAP4.error:
        if cfg:
            raise Problem(
                "Сервер IMAP отклонил команду. Проверьте режим TLS и поддержку операции."
            ) from None
        raise Problem(
            "Яндекс отклонил команду IMAP. Проверьте доступ к ящику, папку и поддержку операции."
        ) from None
    except OSError:
        raise Problem(
            "Соединение IMAP прервано. Проверьте сеть и состояние письма перед повтором."
        ) from None


@contextmanager
def outgoing(account):
    cfg = account.settings
    if cfg and (account.mode != "send" or not cfg.smtp_host):
        raise Problem("Для отправки подключите SMTP в мастере IMAP.")
    context = ssl.create_default_context()
    starttls = cfg is not None and cfg.smtp_security == "starttls"
    try:
        factory = smtplib.SMTP if starttls else smtplib.SMTP_SSL
        with factory(
            cfg.smtp_host if cfg else "smtp.yandex.ru",
            cfg.smtp_port if cfg else 465,
            timeout=25,
            **({} if starttls else {"context": context}),
        ) as smtp:
            if starttls:
                smtp.starttls(context=context)
            try:
                smtp.login(account.login, account.password)
            except UnicodeError:
                raise Problem(
                    "Сервер SMTP не принял кодировку логина или пароля."
                ) from None
            yield smtp
    except (OSError, smtplib.SMTPException):
        raise Problem(
            "Ошибка SMTP. Проверьте доступ и состояние отправки в Почте."
        ) from None


def verify(email, password, mode, *, settings=None):
    if mode not in MODES:
        raise Problem("Выберите режим доступа.")
    email = address(email).lower()
    cfg = None
    if settings is not None:
        cfg = ImapSettings.parse(settings, email, mode)
        if (
            not isinstance(password, str)
            or not password
            or len(password) > 512
            or any(c in password for c in "\r\n\0")
        ):
            raise Problem("Введите пароль почтового ящика без переводов строки.")
    else:
        password = password.strip().replace(" ", "")
        if not password.isascii() or not password.isalnum() or len(password) > 128:
            raise Problem("Скопируйте пароль приложения типа «Почта» из Яндекс ID.")
    account = Account(email, mode, password, settings=cfg)
    with database() as db:
        check_identity(db, account)
    with mailbox(account) as client:
        client.list_folders()
    if mode == "send":
        with outgoing(account):
            pass
    return account


def connect(email, password, mode, *, local_store=False, settings=None):
    save(verify(email, password, mode, settings=settings), local_store=local_store)
