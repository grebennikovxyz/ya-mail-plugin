"""A loopback link can open the OS dialog, but cannot answer it."""

import os
import secrets
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

from .accounts import Problem


def desktop():
    return sys.platform in ("win32", "darwin") or bool(os.environ.get("DISPLAY"))


def ticket(details):
    if not desktop():
        raise Problem(
            "На этом хосте нет графического экрана. Владелец может подключить телефон "
            "в личном терминале командой ya-mail approvals pair."
        )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    path = "/" + secrets.token_urlsafe(32)
    return {
        "url": f"http://127.0.0.1:{port}{path}",
        "port": port,
        "path": path,
        "digest": details["digest"],
        "expires": details["expires"],
        "review": details,
    }


class OpenDialog(BaseHTTPRequestHandler):
    timeout = 2

    def log_message(self, *args):
        pass

    def do_GET(self):
        if (
            self.headers.get_all("Host") != [f"127.0.0.1:{self.server.server_port}"]
            or self.path != self.server.path
            or self.headers.get("Sec-Fetch-Dest", "document") != "document"
        ):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"
        )
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(
            "Проверьте письмо в отдельном окне Ya-Ma на этом компьютере. Ссылка сама по себе не отправляет письмо.".encode()
        )
        self.server.opened = True


def confirm(details, pending):
    import tkinter as tk
    from tkinter import ttk
    from tkinter.scrolledtext import ScrolledText

    root = tk.Tk()
    root.title("Ya-Ma · Подтверждение отправки")
    root.geometry(
        f"{min(720, root.winfo_screenwidth() - 60)}x{min(700, root.winfo_screenheight() - 100)}"
    )
    root.minsize(320, 320)
    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="Проверьте письмо", font=("TkDefaultFont", 15, "bold")).pack(
        anchor="w"
    )
    actions = ttk.Frame(frame)
    actions.pack(side="bottom", fill="x", pady=(12, 0))
    decision = None

    def choose(value):
        nonlocal decision
        decision = value
        root.destroy()

    cancel = ttk.Button(actions, text="Отменить", command=lambda: choose("cancel"))
    cancel.pack(side="left")
    ttk.Button(
        actions, text="Отправить через 30 секунд", command=lambda: choose("send")
    ).pack(side="right")
    cancel.focus_set()
    root.protocol("WM_DELETE_WINDOW", lambda: choose("cancel"))
    root.bind("<Escape>", lambda event: choose("cancel"))
    view = ScrolledText(frame, wrap="word", font="TkDefaultFont", padx=10, pady=10)
    view.pack(fill="both", expand=True, pady=(10, 0))
    for name, key in (
        ("От кого", "from"),
        ("Кому", "to"),
        ("Копия", "cc"),
        ("Скрытая копия", "bcc"),
        ("Тема", "subject"),
        ("Вложения", "attachments"),
        ("Обратите внимание", "warnings"),
    ):
        value = details[key]
        if isinstance(value, list):
            value = "\n".join(value)
        if value:
            view.insert("end", name + "\n", "label")
            view.insert("end", value + "\n\n")
    view.insert("end", "Текст письма\n", "label")
    view.insert("end", details["text"])
    view.tag_configure(
        "label", foreground="#53364f", font=("TkDefaultFont", 10, "bold")
    )
    view.configure(state="disabled")

    def tick():
        if time.time() >= details["expires"] or not pending():
            choose(None)
        else:
            root.after(1000, tick)

    root.after(1000, tick)
    root.mainloop()
    return decision


def wait(ticket, pending):
    with HTTPServer(("127.0.0.1", ticket["port"]), OpenDialog) as server:
        server.timeout = 1
        server.path = ticket["path"]
        server.opened = False
        while time.time() < ticket["expires"] and pending():
            server.handle_request()
            if server.opened:
                return confirm(ticket["review"], pending)
    return None
