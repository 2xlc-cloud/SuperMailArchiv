"""LAN webmail limited to accounts selected on the desktop."""
import base64
import hashlib
import imaplib
import ipaddress
import json
import re
import socket
import sqlite3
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
from web_prefs import Preferences
from protection import seal, unseal

NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")))
ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}
PAGE = 40


def inline_images(message):
    """Resolve MIME Content-IDs without exposing attachments through public URLs."""
    images = {}
    remaining = 15 * 1024 * 1024
    for part in message.walk():
        cid = str(part.get("Content-ID", "")).strip().strip("<>").lower()
        mime = part.get_content_type()
        if not cid or mime not in {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp"}:
            continue
        data = part.get_payload(decode=True)
        if data and len(data) <= remaining:
            images[cid] = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
            remaining -= len(data)
    return images

if getattr(sys, "frozen", False):
    from _bundled_web import FILES
else:
    FILES = {name: (Path(__file__).parent / "web" / name).read_bytes() for name, _ in ASSETS.values()}


def local(ip):
    return any(ipaddress.ip_address(ip) in net for net in NETWORKS)


def check_key(key, separator):
    if not re.fullmatch(r"Konto-[0-9]{1,18}" + separator + r"[0-9]{1,18}", key, re.I):
        raise ValueError


def identity(archive, key, account):
    # Neither a recycled file number nor another archive should inherit a grant.
    fields = [str(archive.folder.resolve()), key, account.host, account.port, account.user]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def shared_accounts(archive, shares):
    allowed, boxes = {}, {}
    if not shares:
        return allowed, boxes
    for path, number, account, password, enabled in archive.account_records():
        key = archive.account_key(path, number)
        config = shares.get(identity(archive, key, account))
        if not enabled or config is None:
            continue
        allowed[key] = account
        if password:
            boxes[key] = Mailbox(account, password, config.get("host") or account.host,
                                 config.get("port", 587), config.get("sender") or account.user,
                                 config.get("user") or account.user, config.get("password") or password)
    return allowed, boxes


class Viewer(ThreadingHTTPServer):
    allow_reuse_address = False

    def __init__(self, archive, host, port, shares=None, preferences=None):
        if not local(host):
            raise ValueError("Bitte eine private IPv4-Adresse wählen.")
        self.archive = archive
        self.shares = shares or {}
        self.preferences = Preferences(preferences)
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
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data: https: http:; "
                         "object-src 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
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
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return self.reply(403)
        archive = server.archive
        if self.command == "POST":
            if url.path not in ("/action", "/prefs") or self.headers.get("Content-Type") != "application/json":
                return self.reply(403)
            if self.headers.get("Origin") != server.url[:-1]:
                return self.reply(403)
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 30 * 1024 * 1024:
                return self.reply(413)
            data = json.loads(self.rfile.read(length))
            allowed, boxes = shared_accounts(archive, server.shares)
            if url.path == "/prefs":
                if not allowed:
                    return self.reply(403)
                server.preferences.update(data)
                return self.result({})
            live = boxes.get(data.get("account"))
            if not live:
                return self.reply(403)
            if data["action"] in ("send", "draft"):
                return self.result(live.submit(data))
            return self.result(live.change(data))
        args = {k: v[0] for k, v in parse_qs(url.query, max_num_fields=10).items()}
        allowed, boxes = shared_accounts(archive, server.shares)
        if url.path == "/profile":
            return self.result([dict(key=k, name=a.user, host=a.host,
                                     sender=boxes[k].sender if k in boxes else None) for k, a in allowed.items()])
        if url.path == "/prefs":
            return self.result(server.preferences.read()) if allowed else self.reply(403)
        account = args.get("account")
        if account:
            check_key(account, "#")
        if not allowed or (account and account not in allowed):
            return self.reply(403)
        live = boxes.get(account)
        online = args.get("live") == "1"
        if online and not live:
            return self.reply(403)
        if url.path == "/tree":
            if online:
                return self.result(live.tree())
            return self.result([dict(key=k, name=a.user, host=a.host, folders=f)
                                for k, a, f in archive.folder_tree() if k in allowed and allowed[k] == a])
        if url.path == "/list":
            if online:
                with live.connect() as client:
                    return self.result(list_page(client, args, PAGE))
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
                                      until=int(args["until"]) if "until" in args else None, counts=counts,
                                      allowed_keys=allowed)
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
            mail = archive.shared_mail(key, allowed)
            if mail is None or (account and mail["account"] != account):
                return self.reply(404)
            raw = mail["raw"]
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
        archived = True
        if online:
            try:
                archived = archive.is_archived(account, args["folder"], key)
            except (sqlite3.Error, OSError):
                archived = None  # Keep live mail readable if the archive is unavailable.
            sender, recipient, subject, sent, body = safe_parse_mail(raw, 0)
            mail = dict(sender=sender, recipient=recipient, subject=subject, sent=sent, body=body,
                        user=live.sender, size=len(raw), folder=args["folder"], mail_id=key)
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
                         html=html, archived=archived, images=inline_images(headers) if html else {},
                         account=account if online else mail["account"],
                         cc=str(headers.get("Cc", "")), reply=str(headers.get("Reply-To", "")),
                         reference=str(headers.get("Message-ID", "")), bcc=str(headers.get("Bcc", "")),
                         files=[item.name for item in items]))


def web_self_test():
    """Exercise the packaged HTTP handler before signing, without accessing any archive."""
    with Viewer(None, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        try:
            for path, marker in (("/", b'id="accounts"'), ("/app.js", b"openMail"),
                                 ("/style.css", b"#reader"), ("/logo.png", b"PNG")):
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
    def __init__(self, root, archive, data):
        self.root, self.archive = root, archive
        self.path = data / "webzugriff.dat"
        self.caption = tk.StringVar(root, "Webzugriff …")
        self.server = self.window = None
        self.host, self.port, self.shares, self.running = "127.0.0.1", 8787, {}, False
        self.inactive = {}
        try:
            config = json.loads(unseal(self.path.read_bytes()))
            self.host, self.port = config["host"], config["port"]
            self.shares, self.running = config["shares"], config["running"]
            self.inactive = config.get("inactive", {})
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            messagebox.showwarning("Webzugriff", "Einstellungen nicht lesbar. Webzugriff bleibt aus.", parent=root)

    def save(self):
        data = dict(host=self.host, port=self.port, shares=self.shares, inactive=self.inactive, running=self.running)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_bytes(seal(json.dumps(data).encode()))
        tmp.replace(self.path)

    def persist(self):
        try:
            self.save()
        except OSError as exc:
            messagebox.showerror("Webzugriff", f"Änderung nur für diese Sitzung gespeichert.\n{exc}", parent=self.root)

    def prune(self, accounts):
        valid = {identity(self.archive, k, a) for k, a in accounts.items()}
        current = {k: v for k, v in self.shares.items() if k in valid}
        inactive = {k: v for k, v in self.inactive.items() if k in valid}
        if current != self.shares or inactive != self.inactive:
            self.inactive = inactive
            self.shares = current
            self.apply()
            if self.window and self.window.winfo_exists():
                self.window.destroy()

    def apply(self):
        if not self.shares:
            self.running = False
            self.stop()
        elif self.server:
            self.server.shares = self.shares
        self.persist()

    def start(self):
        if not self.shares:
            raise ValueError("Bitte mindestens ein Postfach auswählen.")
        if not 1 <= self.port <= 65535:
            raise ValueError("Bitte einen Port von 1 bis 65535 wählen.")
        self.server = Viewer(self.archive, self.host, self.port, self.shares,
                                 self.path.with_name("webansicht.json"))
        threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True).start()
        self.caption.set("Web aktiv …")

    def restore(self):
        if self.running and self.shares:
            try:
                self.start()
            except (ValueError, OSError) as exc:
                messagebox.showwarning("Webzugriff", f"Automatischer Start fehlgeschlagen.\n{exc}", parent=self.root)

    def stop(self):
        # Application shutdown preserves the last explicit Start/Stop selection.
        if self.server:
            self.server.shares = {}
            self.server.shutdown()
            self.server.server_close()
            self.server = None
            self.caption.set("Webzugriff …")

    def smtp_settings(self, parent, account, ident):
        previous = self.shares.get(ident, {})
        win = tk.Toplevel(parent)
        win.title("Versand · " + account.user)
        win.transient(parent)
        panel = ttk.Frame(win, padding=16)
        panel.pack()
        fields = {}
        for row, (key, label, default) in enumerate((
            ("sender", "Absenderadresse", account.user), ("host", "SMTP-Server", account.host),
            ("port", "Port", 587), ("user", "SMTP-Benutzer", account.user), ("password", "Eigenes SMTP-Passwort", "")
        )):
            ttk.Label(panel, text=label).grid(row=row, column=0, sticky="w", padx=6)
            entry = ttk.Entry(panel, width=36, show="*" if key == "password" else "")
            entry.insert(0, previous.get(key) or default)
            entry.grid(row=row, column=1, pady=3)
            fields[key] = entry
        ttk.Label(panel, text="465 für TLS, 587 für STARTTLS. Ohne eigenes Passwort wird das\n"
                  "gespeicherte IMAP-Passwort an diesen SMTP-Server gesendet.").grid(columnspan=2, pady=10)

        def store():
            config = {k: v.get().strip() if k != "password" else v.get() for k, v in fields.items()}
            if (not config["host"] or not config["user"] or config["port"] not in ("465", "587")
                    or not re.fullmatch(r"[^@\s]+@[^@\s]+", config["sender"])):
                messagebox.showerror("Versand", "Absender, Server, Port und Benutzer prüfen.", parent=win)
                return
            config["port"] = int(config["port"])
            if ident in self.shares:
                self.shares = {**self.shares, ident: config}
                self.apply()
            win.destroy()

        ttk.Button(panel, text="Speichern", command=store).grid(columnspan=2)
        win.grab_set()

    def show(self):
        if self.window and self.window.winfo_exists():
            self.window.lift()
            return
        win = self.window = tk.Toplevel(self.root)
        win.title("Webzugriff · SuperNMail")
        win.transient(self.root)
        panel = ttk.Frame(win, padding=18)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="Postfächer für den Webzugriff auswählen", font=("Segoe UI", 12, "bold")).pack(anchor="w")
        ttk.Label(panel, text="Ohne Anmeldung kann jeder mit Netzwerkzugriff ausgewählte Postfächer lesen,\n"
                  "ändern und zum Senden nutzen. HTTP ist unverschlüsselt. Nur im vertrauten LAN nutzen.").pack(anchor="w", pady=6)
        try:
            hosts = sorted({ip for ip in socket.gethostbyname_ex(socket.gethostname())[2] if local(ip)})
        except OSError:
            hosts = []
        host = tk.StringVar(win, self.host)
        port = tk.StringVar(win, str(self.port))
        line = ttk.Frame(panel)
        line.pack(fill="x", pady=10)
        ttk.Label(line, text="IPv4").pack(side="left")
        choice = ttk.Combobox(line, textvariable=host, values=list(dict.fromkeys(["127.0.0.1", *hosts, self.host])))
        choice.pack(side="left", padx=8)
        ttk.Label(line, text="Port").pack(side="left")
        entry = ttk.Entry(line, textvariable=port, width=7)
        entry.pack(side="left", padx=8)
        accounts = self.archive.saved_accounts()
        listing = ttk.Frame(panel)
        listing.pack(fill="both", expand=True)
        canvas = tk.Canvas(listing, height=min(7, max(1, len(accounts))) * 44, highlightthickness=0,
                           bg=ttk.Style().lookup("TFrame", "background") or "#eeeeee")
        scroll = ttk.Scrollbar(listing, command=canvas.yview)
        scroll.pack(side="right", fill="y")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(fill="both", expand=True)
        inner = ttk.Frame(canvas)
        slot = canvas.create_window(0, 0, anchor="nw", window=inner)
        inner.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(slot, width=e.width))
        if not accounts:
            ttk.Label(inner, text="Noch keine Konten eingerichtet.").pack(anchor="w")
        for key, account in accounts.items():
            ident = identity(self.archive, key, account)
            checked = tk.BooleanVar(win, ident in self.shares)
            row = ttk.Frame(inner, padding=(0, 3))
            row.pack(fill="x")
            smtp = ttk.Button(row, text="SMTP …", command=lambda a=account, i=ident: self.smtp_settings(win, a, i))
            smtp.pack(side="right")
            smtp.configure(state="normal" if checked.get() else "disabled")
            suffix = "" if self.archive.account_password(key) else " · nur Archiv"
            def change(i=ident, flag=checked, btn=smtp):
                updated = self.shares.copy()
                if flag.get():
                    updated[i] = self.inactive.pop(i, {})
                else:
                    self.inactive[i] = updated.pop(i, {})
                btn.configure(state="normal" if flag.get() else "disabled")
                self.shares = updated
                self.apply()
                update()
            ttk.Checkbutton(row, text=account.label + suffix, variable=checked, command=change).pack(side="left")
        ttk.Label(panel, text="Häkchen wirken sofort. Ohne gespeichertes Kennwort ist nur das Archiv verfügbar.\n"
                  "Der letzte Start-/Stopp-Zustand bleibt beim Beenden erhalten.").pack(anchor="w", pady=8)
        url = tk.StringVar(win)
        ttk.Entry(panel, textvariable=url, state="readonly").pack(fill="x", pady=(3, 10))

        def update():
            running = self.server
            url.set(running.url if running else "")
            choice.configure(state="disabled" if running else "readonly")
            entry.configure(state="disabled" if running else "normal")
            toggle.configure(text="Stoppen" if running else "Starten", state="normal" if self.shares else "disabled")
            launch.configure(state="normal" if running else "disabled")

        def switch():
            if self.server:
                self.stop()
                self.running = False
            else:
                try:
                    self.host, self.port = host.get(), int(port.get())
                    self.start()
                except (ValueError, OSError) as exc:
                    messagebox.showerror("Webzugriff", str(exc), parent=win)
                    return
                self.running = True
            self.persist()
            update()

        toggle = ttk.Button(panel, command=switch)
        toggle.pack(side="left")
        launch = ttk.Button(panel, text="Im Browser öffnen", command=lambda: webbrowser.open(url.get()))
        launch.pack(side="right")
        update()
