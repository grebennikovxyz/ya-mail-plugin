"""Temporary setup form on loopback, also usable via a personal SSH tunnel."""

import base64
import hashlib
import hmac
import secrets
import sys
import time
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

from keyring.errors import KeyringError

from . import wizard
from .accounts import MODES, ImapSettings, Problem
from .transport import connect

STYLE = """
:root{font:17px/1.5 system-ui;color:#183044;background:#f7f8fa}
main{max-width:37rem;margin:auto;padding:.8rem 1rem 3rem} h1{line-height:1.2}
h2{font-size:1.2rem;margin-bottom:.3rem} p{margin:.3rem 0 .8rem}
label{display:block;margin:1rem 0 .25rem} input,select,button{font:inherit;box-sizing:border-box}
input,select{width:100%;padding:.55rem;border:1px solid #6e7f89;border-radius:.3rem}
fieldset{min-width:0;border:0;padding:0;margin:0}
input:disabled,select:disabled{background:#edf1f5;color:#42586a;opacity:1;-webkit-text-fill-color:#42586a}
.preset{display:flex;align-items:center;gap:.6rem;font-weight:600;cursor:pointer}
#preset{width:1.2rem;height:1.2rem;flex:none;margin:0;accent-color:#194568}
.hint{font-size:.92rem;color:#42586a}
.ports{display:grid;grid-template-columns:minmax(0,3fr) minmax(0,2fr);gap:.8rem}
a{color:#125686}button{margin-top:1rem;padding:.65rem 1rem;background:#194568;border:0;color:white;border-radius:.3rem}
"""
STEPS = "".join(
    f"<section><h2>{i}. {escape(title)}</h2><p>{escape(hint)}</p>"
    f'<a href="{url}" target="_blank" rel="noreferrer">{link}</a></section>'
    for i, ((title, hint, url), link) in enumerate(
        zip(
            wizard.STEPS, ("Настройки почтовых программ", "Пароли приложений Яндекс ID")
        ),
        1,
    )
)
OPTIONS = "".join(
    f'<option value="{mode}">{name}</option>'
    for mode, name in zip(MODES, wizard.MODENAMES)
)
FORM = (
    STEPS
    + f"""
<h2>3. Подключите ящик к агенту</h2>
<form method="post" action="/" autocomplete="off">
<label for="pair">Код мастера из вашего терминала</label><input id="pair" name="pair" required>
<label for="email">Полный адрес ящика</label><input id="email" name="email" type="email" required>
<label for="password">Пароль приложения из шага 2</label><input id="password" name="password" type="password" required>
<label for="mode">Что разрешить агенту</label><select id="mode" name="mode">{OPTIONS}</select>
<button>Проверить и подключить</button></form>"""
)


IMAP_SCRIPT = """
const get = id => document.getElementById(id);
const preset = get("preset");
function updateMode() {
  const send = get("mode").value === "send";
  get("outgoing").hidden = !send;
  get("outgoing").disabled = preset.checked || !send;
}
function updatePreset() {
  const locked = preset.checked;
  get("password").value = get("login").value = "";
  get("password-label").textContent = locked ? "Пароль приложения Яндекса" : "Пароль аккаунта";
  get("app-password-help").hidden = !locked;
  get("incoming").disabled = locked;
  updateMode();
  for (const prefix of ["", "smtp_"]) {
    const host = get(prefix + "host");
    host.value = locked ? host.defaultValue : "";
    get(prefix + "security").value = "tls";
    get(prefix + "security").onchange();
  }
}
for (const [prefix, tls, starttls] of [["", 993, 143], ["smtp_", 465, 587]]) {
  const security = get(prefix + "security");
  security.onchange = () => { get(prefix + "port").value = security.value === "tls" ? tls : starttls; };
}
preset.onchange = updatePreset;
get("mode").onchange = updateMode;
updatePreset();
"""
IMAP_HASH = base64.b64encode(hashlib.sha256(IMAP_SCRIPT.encode()).digest()).decode()


def imap_form(email):
    fixed = f'value="{escape(email, quote=True)}" readonly' if email else ""
    return f"""
<p>Вводите пароль только в этом окне. В чат его отправлять нельзя.</p>
<form method="post" action="/" autocomplete="off">
<label for="pair">Код мастера из вашего терминала</label><input id="pair" name="pair" required>
<h2>1. Входящая почта</h2>
<label for="email">Полный адрес ящика</label><input id="email" name="email" type="email" {fixed} required>
<label class="preset"><input type="checkbox" id="preset" name="preset" value="yandex" checked aria-describedby="hint">Использовать настройки Яндекса</label>
<p class="hint" id="hint">Для другого сервера снимите галочку и укажите настройки из инструкции провайдера. При переключении пароль сбросится.</p>
<fieldset id="incoming" disabled aria-label="Настройки IMAP">
<label for="host">Сервер IMAP</label><input id="host" name="host" value="imap.yandex.ru" placeholder="imap.example.org" required>
<div class="ports"><div><label for="security">Защита IMAP</label><select id="security" name="security">
<option value="tls">TLS</option><option value="starttls">STARTTLS</option></select></div>
<div><label for="port">Порт IMAP</label><input id="port" name="port" type="number" min="1" max="65535" value="993" required></div></div>
<label for="login">Логин, если отличается от адреса</label><input id="login" name="login" placeholder="Автоматически">
</fieldset>
<h2>2. Вход и права доступа</h2>
<label for="password" id="password-label">Пароль приложения Яндекса</label><input id="password" name="password" type="password" maxlength="512" required>
<p class="hint" id="app-password-help"><a href="{wizard.PASSWORDS}" target="_blank" rel="noopener noreferrer">Создать пароль приложения в Яндекс ID</a>. Выберите «Почта» и вставьте полученный пароль в поле выше.</p>
<label for="mode">Что разрешить агенту</label><select id="mode" name="mode">{OPTIONS}</select>
<fieldset id="outgoing" disabled hidden aria-label="Настройки SMTP">
<h2>3. Исходящая почта</h2>
<p>Для SMTP используются те же логин и пароль. Укажите только доверенный сервер.</p>
<label for="smtp_host">Сервер SMTP</label><input id="smtp_host" name="smtp_host" value="smtp.yandex.ru" placeholder="smtp.example.org" required>
<div class="ports"><div><label for="smtp_security">Защита SMTP</label><select id="smtp_security" name="smtp_security">
<option value="tls">TLS</option><option value="starttls">STARTTLS</option></select></div>
<div><label for="smtp_port">Порт SMTP</label><input id="smtp_port" name="smtp_port" type="number" min="1" max="65535" value="465" required></div></div>
</fieldset>
<button>Проверить и подключить</button></form><script>{IMAP_SCRIPT}</script>"""


def handler(
    pairing_code, *, public_origin=None, path="/", email="", deadline=None, imap=False
):
    template = imap_form(email) if imap else FORM
    heading = "Подключить IMAP" if imap else "Подключение Яндекс Почты"
    form = template.replace('action="/"', f'action="{escape(path, quote=True)}"')
    if deadline is not None:
        form = form.replace("из вашего терминала", "из вашего личного чата")

    if sys.platform == "linux":
        checkbox = (
            '<label><input style="width:auto" type="checkbox" name="local" value="yes"> '
            "Разрешить хранение с локальным ключом пользователя службы на личном Linux-сервере.</label>"
        )
        form = form.replace("<button>", checkbox + "<button>", 1)

    # Don't switch a custom mailbox back to Yandex on a failed submission.
    manual_form = form.replace('value="yandex" checked', 'value="yandex"', 1)

    class Setup(BaseHTTPRequestHandler):
        timeout = 8

        def log_message(self, *args):
            pass  # Never log requests or form fields.

        @property
        def origin(self):
            return public_origin or f"http://127.0.0.1:{self.server.server_port}"

        def page(self, status, body):
            html = (
                f'<!doctype html><html lang="ru"><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width,initial-scale=1">'
                f"<title>Подключение Ya-Ma</title><style>{STYLE}</style>"
                f"<main><h1>{heading}</h1>{body}</main></html>"
            ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            # A no-referrer policy also suppresses Origin on browser form posts.
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
                + (f"; script-src 'sha256-{IMAP_HASH}'" if imap else ""),
            )
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def allowed(self):
            return (
                self.path == path
                and self.headers.get("Host") == urlsplit(self.origin).netloc
            )

        def do_GET(self):
            if not self.allowed():
                return self.page(404, "Страница не найдена.")
            self.page(200, form)

        def do_POST(self):
            # Closing a socket with unread form bytes can reset the connection
            # before the browser sees a rejection. Never parse an untrusted form.
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                size = 0
            body = (
                self.rfile.read(size) if 0 < size <= (16384 if imap else 4096) else b""
            )
            if not self.allowed() or self.headers.get("Origin") != self.origin:
                return self.page(403, "Откройте страницу по адресу из терминала.")
            if getattr(self.server, "connected", False) or (
                deadline is not None and time.monotonic() >= deadline
            ):
                return self.page(
                    410, "Срок ссылки истёк. Запросите подключение ещё раз."
                )
            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                return self.page(415, "Используйте форму мастера.")
            retry = manual_form
            try:
                if not body or len(body) != size:
                    raise ValueError
                fields = parse_qs(
                    body.decode(),
                    strict_parsing=True,
                    max_num_fields=12 if imap else 5,
                    keep_blank_values=imap,
                    errors="strict",
                )
                local = fields.pop("local", None)
                if local is not None and (sys.platform != "linux" or local != ["yes"]):
                    raise ValueError
                expected = {"pair", "email", "password", "mode"}
                custom = imap and "preset" not in fields
                if custom:
                    settings_fields = set(ImapSettings.__annotations__)
                    # Older forms also submit the SMTP fields in read-only mode.
                    if fields.get("mode") != ["send"] and not any(
                        k.startswith("smtp_") for k in fields
                    ):
                        settings_fields = {
                            k for k in settings_fields if not k.startswith("smtp_")
                        }
                    expected.update(settings_fields)
                elif imap and fields.pop("preset") != ["yandex"]:
                    raise ValueError
                if set(fields) != expected or any(len(v) != 1 for v in fields.values()):
                    raise ValueError
                if not custom:
                    retry = form
            except (ValueError, UnicodeError):
                return self.page(400, "<p role='alert'>Заполните все поля.</p>" + retry)
            if not hmac.compare_digest(
                fields["pair"][0].encode(), pairing_code.encode()
            ):
                return self.page(
                    403,
                    "<p role='alert'>Введите код, полученный при запуске мастера.</p>"
                    + retry,
                )
            if email and email != fields["email"][0].strip().lower():
                return self.page(400, "Адрес не совпадает с выбранным ящиком.")
            if deadline is not None and time.monotonic() >= deadline:
                return self.page(410, "Срок подключения истёк.")
            try:
                options = {"local_store": True} if local else {}
                if custom:
                    options["settings"] = {k: fields[k][0] for k in settings_fields}
                connect(
                    fields["email"][0],
                    fields["password"][0],
                    fields["mode"][0],
                    **options,
                )
            except Problem as exc:
                return self.page(400, f"<p role='alert'>{escape(str(exc))}</p>" + retry)
            except KeyringError:
                return self.page(
                    503,
                    "Хранилище паролей на хосте агента недоступно. Попросите администратора открыть его, затем повторите подключение.",
                )
            self.server.connected = True
            self.page(
                200,
                "<p>Ящик подключён. Закройте эту вкладку и попросите агента показать входящие.</p>",
            )

    return Setup


def serve(port, *, imap=False):
    pairing_code = secrets.token_urlsafe(18)
    try:
        server = HTTPServer(("127.0.0.1", port), handler(pairing_code, imap=imap))
    except OSError:
        raise Problem("Порт мастера занят. Выберите другой через --port.") from None
    with server:
        server.connected = False
        url = f"http://127.0.0.1:{server.server_port}/"
        print(
            f"Откройте {url}\nКод мастера: {pairing_code}\nОстановка: Ctrl+C.",
            flush=True,
        )
        while not server.connected:
            server.handle_request()
