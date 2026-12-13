"""Read-only archive with optional live webmail for one desktop-selected account."""
import imaplib
import ipaddress
import json
import re
import secrets
import socket
import sys
import threading
import tkinter as tk
import webbrowser
from http.client import HTTPConnection
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import ttk, messagebox
from urllib.parse import parse_qs, quote, urlsplit

from archive import attachments_from, display_text, safe_parse_mail
from webmail import Mailbox, MailError, list_page
from program_icon import png_logo

NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")))
ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}
PAGE = 40

if getattr(sys, "frozen", False):
    from _bundled_web import FILES
else:
    FILES = {name: (Path(__file__).parent / "web" / name).read_bytes() for name, _ in ASSETS.values()}


def local(ip):
    return any(ipaddress.ip_address(ip) in net for net in NETWORKS)


def check_key(key, separator):
    if not re.fullmatch(r"Konto-[0-9]{1,18}" + separator + r"[0-9]{1,18}", key, re.I):
        raise ValueError


class Viewer(ThreadingHTTPServer):
    allow_reuse_address = False

    def __init__(self, archive, host, port, mailbox=None):
        if not local(host):
            raise ValueError("Bitte eine private IPv4-Adresse wählen.")
        self.archive = archive
        self.mailbox = mailbox
        self.code = secrets.token_urlsafe(12)
        self.slots = threading.BoundedSemaphore(12)
        super().__init__((host, port), Request)
        self.authority = host if self.server_port == 80 else "%s:%d" % self.server_address
        self.url = "http://" + self.authority + "/"

    def verify_request(self, request, client_address):
        request.settimeout(15)
        return local(client_address[0]) and self.slots.acquire(False)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Request(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Keep search terms and mail identifiers out of logs.

    def reply(self, status, data=b"", mime="text/plain", filename=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; "
                         "object-src 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        if filename:
            safe = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", filename)
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(safe))
        self.end_headers()
        self.wfile.write(data)

    def result(self, value):
        self.reply(200, json.dumps(value).encode(), "application/json")

    def do_GET(self):
        try:
            self.dispatch()
        except MailError as error:
            self.reply(422, str(error).encode(), "text/plain; charset=utf-8")
        except (ConnectionError, TimeoutError):
            try:
                self.reply(504)
            except OSError:
                pass
        except (imaplib.IMAP4.error, OSError):
            self.reply(502)
        except (ValueError, KeyError, IndexError):
            self.reply(400)
        except Exception:
            self.reply(500)

    do_POST = do_GET

    def dispatch(self):
        server = self.server
        if self.headers.get("Host") != server.authority:
            return self.reply(403)
        url = urlsplit(self.path)
        if self.command == "GET" and url.path in ASSETS:
            name, mime = ASSETS[url.path]
            return self.reply(200, FILES[name], mime + "; charset=utf-8")
        if url.path == "/logo.png":
            return self.reply(200, png_logo(64), "image/png")
        if not secrets.compare_digest(self.headers.get("Authorization", "").encode(), ("Bearer " + server.code).encode()):
            return self.reply(401)
        archive = server.archive
        live = server.mailbox
        if self.command == "POST":
            if not live or url.path != "/action" or self.headers.get("Content-Type") != "application/json":
                return self.reply(403)
            if self.headers.get("Origin", server.url[:-1]) != server.url[:-1]:
                return self.reply(403)
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 30 * 1024 * 1024:
                return self.reply(413)
            data = json.loads(self.rfile.read(length))
            if data["action"] in ("send", "draft"):
                return self.result(live.submit(data))
            return self.result(live.change(data))
        args = {k: v[0] for k, v in parse_qs(url.query, max_num_fields=10).items()}
        if url.path == "/profile":
            return self.result(dict(sender=live.sender if live else None))
        online = args.get("live") == "1"
        if online and not live:
            return self.reply(403)
        if url.path == "/tree":
            if online:
                return self.result(live.tree())
            return self.result([dict(key=k, name=a.user, host=a.host, folders=f)
                                for k, a, f in archive.folder_tree()])
        if url.path == "/list":
            if online:
                with live.connect() as client:
                    return self.result(list_page(client, args, PAGE))
            account = args.get("account")
            if account:
                check_key(account, "#")
            offset = int(args.get("offset", 0))
            query = args.get("q", "")
            if not 0 <= offset <= 10000000 or len(query) > 250 or len(query.split()) > 30:
                raise ValueError
            order = args.get("sort", "date")
            if order not in ("date", "old", "sender", "subject", "size"):
                raise ValueError
            counts = []
            rows = archive.find_mails(query, offset, PAGE + 1, account, args.get("folder"),
                                      "date" if order == "old" else order, order in ("date", "size"),
                                      attachments_only=args.get("attach") == "1", only_suspicious=args.get("spam") == "1",
                                      since=int(args["since"]) if "since" in args else None,
                                      until=int(args["until"]) if "until" in args else None, counts=counts)
            fields = ("key", "sender", "subject", "sent", "has_attachments", "size")
            return self.result(dict(total=sum(counts), more=len(rows) > PAGE,
                                    rows=[{k: row[k] for k in fields} for row in rows[:PAGE]]))
        if url.path not in ("/mail", "/file", "/eml"):
            return self.reply(404)
        key = args["key"]
        if online:
            raw = live.raw(args["folder"], key)
        else:
            check_key(key, ":")
            row = archive.get_mail(key, raw=True)
            if row is None:
                return self.reply(404)
            raw = row["raw"]
        if url.path == "/eml":
            return self.reply(200, raw, "application/octet-stream", key.replace(":", "-") + ".eml")
        try:
            items = attachments_from(raw)
        except Exception:
            items = []
        if url.path == "/file":
            index = int(args["index"])
            if index < 0:
                raise ValueError
            item = items[index]
            return self.reply(200, item.read(), "application/octet-stream", item.name)
        if online:
            sender, recipient, subject, sent, body = safe_parse_mail(raw, 0)
            mail = dict(sender=sender, recipient=recipient, subject=subject, sent=sent, body=body,
                        user=live.sender, size=len(raw), folder=args["folder"], mail_id=key)
        else:
            mail = archive.get_mail(key)
        if not mail:
            return self.reply(404)
        fields = ("sender", "recipient", "subject", "sent", "folder", "user", "size", "mail_id")
        headers = BytesParser(policy=policy.default).parsebytes(raw)
        html = None
        try:
            part = headers.get_body(preferencelist=("html",))
            if part:
                html = part.get_content()
        except (LookupError, UnicodeError, ValueError):
            pass
        self.result(dict({k: mail[k] for k in fields}, body=display_text(raw) or mail["body"],
                         html=html,
                         cc=str(headers.get("Cc", "")), reply=str(headers.get("Reply-To", "")),
                         reference=str(headers.get("Message-ID", "")), bcc=str(headers.get("Bcc", "")),
                         files=[item.name for item in items]))


def web_self_test():
    """Exercise the packaged HTTP handler before signing, without accessing any archive."""
    with Viewer(None, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        try:
            for path, marker in (("/", b'id="login"'), ("/app.js", b"openMail"),
                                 ("/style.css", b"#login"), ("/logo.png", b"PNG")):
                client = HTTPConnection(*server.server_address, timeout=5)
                try:
                    client.request("GET", path)
                    response = client.getresponse()
                    if response.status != 200 or marker not in response.read():
                        return False
                finally:
                    client.close()
            return True
        finally:
            server.shutdown()


class WebAccess:
    def __init__(self, root, archive):
        self.root, self.archive = root, archive
        self.caption = tk.StringVar(root, "Webzugriff …")
        self.server = self.window = None

    def stop(self):
        if self.server:
            self.server.code = secrets.token_urlsafe(24)
            self.server.mailbox = None
            self.server.shutdown()
            self.server.server_close()
            self.server = None
            self.caption.set("Webzugriff …")

    def show(self):
        if self.window and self.window.winfo_exists():
            self.window.lift()
            return
        win = self.window = tk.Toplevel(self.root)
        win.title("Webzugriff · SuperNMailArchiv")
        win.transient(self.root)
        panel = ttk.Frame(win, padding=20)
        panel.pack()
        ttk.Label(panel, text="Alle Archivkonten und Anhänge zum Lesen freigeben\n"
                  "HTTP ist unverschlüsselt. Nur in einem vertrauenswürdigen LAN verwenden.").pack(anchor="w")
        try:
            hosts = sorted({ip for ip in socket.gethostbyname_ex(socket.gethostname())[2] if local(ip)})
        except OSError:
            hosts = []
        host = tk.StringVar(win, self.server.server_address[0] if self.server else "127.0.0.1")
        port = tk.StringVar(win, str(self.server.server_port if self.server else 8787))
        line = ttk.Frame(panel)
        line.pack(fill="x", pady=14)
        ttk.Label(line, text="IPv4").pack(side="left")
        choice = ttk.Combobox(line, textvariable=host, values=["127.0.0.1", *hosts])
        choice.pack(side="left", padx=8)
        ttk.Label(line, text="Port").pack(side="left")
        entry = ttk.Entry(line, textvariable=port, width=7)
        entry.pack(side="left", padx=8)
        active = self.server.mailbox if self.server else None
        enabled = tk.BooleanVar(win, bool(active))
        options = ttk.Frame(panel)
        accounts = list(self.archive.saved_accounts().items())
        select = ttk.Combobox(options, state="readonly", values=[a.label for _, a in accounts])
        ttk.Label(options, text="IMAP-Konto").grid(row=0, column=0, sticky="w")
        select.grid(row=0, column=1, sticky="ew")
        options.columnconfigure(1, weight=1)
        values = {}
        for i, label in enumerate(("IMAP-Passwort¹", "Absenderadresse", "SMTP-Server", "SMTP-Port",
                                   "SMTP-Benutzer", "SMTP-Passwort²"), 1):
            ttk.Label(options, text=label).grid(row=i, column=0, sticky="w", padx=(0, 10))
            values[i] = ttk.Entry(options, show="*" if i in (1, 6) else "")
            values[i].grid(row=i, column=1, sticky="ew", pady=1)
        ttk.Label(options, text="¹ Leer für gespeichertes Passwort   ² Leer für IMAP-Passwort\n"
                  "465 für TLS, 587 für STARTTLS. SMTP-Server vor Freigabe prüfen.\n"
                  "Jeder mit Code kann senden und das Live-Postfach ändern.").grid(columnspan=2, sticky="w")

        def defaults(event=None):
            if select.current() < 0:
                return
            a = accounts[select.current()][1]
            for value in values.values():
                value.delete(0, "end")
            previous = active if active and active.account == a else None
            for i, text in ((2, previous.sender if previous else a.user),
                            (3, previous.host if previous else ""),
                            (4, previous.port if previous else 587), (5, previous.smtp_user if previous else a.user)):
                values[i].insert(0, text)

        if accounts:
            select.current(next((i for i, (_, a) in enumerate(accounts) if active and active.account == a), 0))
            defaults()
        select.bind("<<ComboboxSelected>>", defaults)
        placeholder = ttk.Frame(panel)
        placeholder.pack(fill="x")

        def reveal():
            if enabled.get():
                options.pack(fill="x", before=placeholder, pady=5)
            else:
                options.pack_forget()

        checkbox = ttk.Checkbutton(panel, text="Live-Postfach mit IMAP und SMTP freigeben",
                                   variable=enabled, command=reveal)
        checkbox.pack(anchor="w", before=placeholder)
        reveal()

        def mailbox():
            if not enabled.get():
                return None
            if select.current() < 0:
                raise ValueError("Bitte zuerst ein IMAP-Konto einrichten.")
            key, account = accounts[select.current()]
            if self.archive.saved_accounts().get(key) != account:
                raise ValueError("Konten geändert. Bitte Dialog neu öffnen.")
            password = values[1].get() or self.archive.account_password(key)
            address, smtp, number, user = (values[i].get().strip() for i in range(2, 6))
            if not password or not smtp or not user or not re.fullmatch(r"[^@\s]+@[^@\s]+", address):
                raise ValueError("Bitte Passwort, Absenderadresse und SMTP-Daten prüfen.")
            if number not in ("465", "587"):
                raise ValueError("Bitte SMTP-Port 465 oder 587 wählen.")
            return Mailbox(account, password, smtp, int(number), address, user, values[6].get() or password)

        url, code = tk.StringVar(win), tk.StringVar(win)
        for label, variable in (("Adresse", url), ("Zugangscode", code)):
            ttk.Label(panel, text=label).pack(anchor="w")
            ttk.Entry(panel, textvariable=variable, state="readonly").pack(fill="x", pady=(3, 10))

        def update():
            running = self.server
            url.set(running.url if running else "")
            code.set(running.code if running else "")
            choice.configure(state="disabled" if running else "readonly")
            entry.configure(state="disabled" if running else "normal")
            checkbox.configure(state="disabled" if running else "normal")
            select.configure(state="disabled" if running else "readonly")
            for value in values.values():
                value.configure(state="disabled" if running else "normal")
            toggle.configure(text="Stoppen" if running else "Starten")
            launch.configure(state="normal" if running else "disabled")
            self.caption.set("Web aktiv …" if running else "Webzugriff …")

        def switch():
            if self.server:
                self.stop()
            else:
                try:
                    if not 1 <= int(port.get()) <= 65535:
                        raise ValueError
                    self.server = Viewer(self.archive, host.get(), int(port.get()), mailbox())
                    for i in (1, 6):
                        values[i].delete(0, "end")
                except (ValueError, OSError) as exc:
                    messagebox.showerror("Webzugriff", str(exc) or "Ungültiger Port.", parent=win)
                    return
                threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True).start()
            update()

        toggle = ttk.Button(panel, command=switch)
        toggle.pack(side="left")
        launch = ttk.Button(panel, text="Im Browser öffnen", command=lambda: webbrowser.open(url.get()))
        launch.pack(side="right")
        update()
