"""LAN webmail limited to accounts selected on the desktop."""
import base64
import hashlib
import imaplib
import ipaddress
import json
import re
import socket
import sqlite3
import ssl
import sys
import threading
import tkinter as tk
import webbrowser
from http.client import HTTPConnection, HTTPSConnection
from email import policy
from email.parser import BytesParser
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import ttk, messagebox, filedialog
from urllib.parse import parse_qs, quote, urlsplit

from archive import attachments_from, display_text, safe_parse_mail, spam_info
from webmail import Mailbox, MailError, list_page, spam_note
from settings import Settings
from appearance import FONT
from program_icon import png_logo
from web_prefs import Preferences, IDLE_MINUTES
from web_auth import Auth, Locked, password_record, REMEMBERED, IDLE
import web_cert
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

    def __init__(self, archive, host, port, shares=None, preferences=None, auth=None, tls=None):
        if not local(host):
            raise ValueError("Bitte eine private IPv4-Adresse wählen.")
        self.archive = archive
        self.shares = shares or {}
        self.preferences = Preferences(preferences)
        self.data_folder = Path(preferences).parent if preferences else None
        self.auth = auth or Auth()
        self.auth.idle = self.idle_seconds
        # Only this PC itself may use the webmailer without a password.
        self.protected = not ipaddress.ip_address(host).is_loopback
        self.tls = tls
        self.slots = threading.BoundedSemaphore(12)
        super().__init__((host, port), Request)
        scheme, standard = ("https", 443) if tls else ("http", 80)
        self.authority = host if self.server_port == standard else "%s:%d" % self.server_address
        self.url = scheme + "://" + self.authority + "/"

    def idle_seconds(self):
        """Time without action after which a session ends; set in the webmailer, one hour by default."""
        try:
            minutes = int(self.preferences.read().get("idle", ""))
        except ValueError:
            return IDLE
        return minutes * 60 if minutes in IDLE_MINUTES else IDLE

    def spam_threshold(self):
        """The limit chosen in the desktop app; read each time, so a change there applies at once."""
        return Settings(self.data_folder)["spam_threshold"] if self.data_folder else 5

    def verify_request(self, request, client_address):
        request.settimeout(15)
        return local(client_address[0]) and self.slots.acquire(False)

    def finish_request(self, request, client_address):
        # In the request's own thread: a slow client must not hold up the others.
        if not self.tls:
            return super().finish_request(request, client_address)
        if request.recv(1, socket.MSG_PEEK) != b"\x16":  # Not TLS: send old http bookmarks to https.
            request.recv(65536)
            request.sendall(("HTTP/1.1 301 Moved Permanently\r\nLocation: " + self.url +
                             "\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").encode("ascii"))
            return
        with self.tls.wrap_socket(request, server_side=True) as secure:
            super().finish_request(secure, client_address)

    def handle_error(self, request, client_address):
        pass  # Aborted handshakes (certificate not accepted yet) are normal.

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Request(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Keep search terms and mail identifiers out of logs.

    def reply(self, status, data=b"", mime="text/plain", filename=None, cookie=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https: http:; frame-src 'self' blob:; "
                         "object-src 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if filename:
            safe = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", filename)
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(safe))
        self.end_headers()
        self.wfile.write(data)

    def result(self, value, cookie=None):
        self.reply(200, json.dumps(value).encode(), "application/json", cookie=cookie)

    def cookie_name(self):
        return "snm%d" % self.server.server_port

    def token(self):
        try:
            item = SimpleCookie(self.headers.get("Cookie", "")).get(self.cookie_name())
        except CookieError:
            return ""
        return item.value if item else ""

    def cookie(self, value, age=None):
        return (f"{self.cookie_name()}={value}; HttpOnly; SameSite=Strict; Path=/"
                + ("; Secure" if self.server.tls else "") + (f"; Max-Age={age}" if age is not None else ""))

    def authorized(self):
        if self.server.auth.record:
            return self.server.auth.check(self.token())
        return not self.server.protected

    def denied(self):
        # An empty text asks for the password, otherwise there is none to ask for.
        text = "" if self.server.auth.record else "Bitte zuerst am PC unter „Webzugriff“ ein Passwort festlegen."
        self.reply(401, text.encode(), "text/plain; charset=utf-8")

    def login(self, data):
        password, remember = data.get("password"), data.get("remember") is True
        if not isinstance(password, str) or len(password) > 200:
            raise ValueError
        try:
            token = self.server.auth.login(self.client_address[0], password, remember)
        except Locked:
            raise MailError("Zu viele Versuche. Bitte eine Minute warten.") from None
        if not token:
            raise MailError("Passwort falsch.")
        self.result({}, self.cookie(token, REMEMBERED if remember else None))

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
            if url.path not in ("/action", "/prefs", "/login", "/logout", "/alive") or self.headers.get("Content-Type") != "application/json":
                return self.reply(403)
            if self.headers.get("Origin") != server.url[:-1]:
                return self.reply(403)
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= (2048 if url.path == "/login" else 30 * 1024 * 1024):
                return self.reply(413)
            data = json.loads(self.rfile.read(length))
            if url.path == "/login":
                return self.login(data)
            if url.path == "/logout":
                server.auth.logout(self.token())
                return self.result({}, self.cookie("", 0))
            if not self.authorized():
                return self.denied()
            if url.path == "/alive":
                server.auth.touch(self.token())
                return self.result({})
            allowed, boxes = shared_accounts(archive, server.shares)
            if url.path == "/prefs":
                if not allowed:
                    return self.reply(403)
                server.preferences.update(data)
                return self.result({})
            live = boxes.get(data.get("account"))
            if not live:
                return self.reply(403)
            if data["action"] in ("send", "draft", "discard"):
                return self.result(live.submit(data))
            result = live.change(data)
            if "renamed" in result:
                try:
                    archive.rename_folder(data["account"], *result["renamed"])
                except (sqlite3.Error, OSError):
                    raise MailError("Ordner umbenannt, das Archiv am PC konnte aber nicht angepasst werden.") from None
            return self.result(result)
        # Everything that follows gives access to mail: nothing without a session.
        if not self.authorized():
            return self.denied()
        args = {k: v[0] for k, v in parse_qs(url.query, max_num_fields=10).items()}
        allowed, boxes = shared_accounts(archive, server.shares)
        if url.path == "/auth":
            return self.result({"login": bool(server.auth.record)})
        if url.path == "/profile":
            return self.result([dict(key=k, name=a.user, host=a.host,
                                     sender=boxes[k].sender if k in boxes else None) for k, a in allowed.items()])
        if url.path == "/prefs":
            return self.result(server.preferences.read()) if allowed else self.reply(403)
        if url.path == "/contacts":
            return self.result(archive.contacts(allowed)) if allowed else self.reply(403)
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
                    def lookup(validity, words):
                        try:
                            return archive.live_search(account, args["folder"], validity, words)
                        except (sqlite3.Error, OSError):
                            return None  # The server can still search.
                    return self.result(list_page(client, args, PAGE, lookup, server.spam_threshold()))
            offset = int(args.get("offset", 0))
            query = args.get("q", "")
            if not 0 <= offset <= 10000000 or len(query) > 250 or len(query.split()) > 30:
                raise ValueError
            order = args.get("sort", "date")
            if order not in ("date", "old", "sender", "subject", "size"):
                raise ValueError
            counts = []
            threshold = server.spam_threshold()
            rows = archive.find_mails(query, offset, PAGE + 1, account, args.get("folder"),
                                      "date" if order == "old" else order, order in ("date", "size"),
                                      attachments_only=args.get("attach") == "1", only_suspicious=args.get("spam") == "1", threshold=threshold,
                                      since=int(args["since"]) if "since" in args else None,
                                      until=int(args["until"]) if "until" in args else None, counts=counts,
                                      allowed_keys=allowed)
            fields = ("key", "sender", "subject", "sent", "has_attachments", "size")
            return self.result(dict(total=sum(counts), more=len(rows) > PAGE,
                                    rows=[dict({k: row[k] for k in fields}, spam=spam_note(
                                        row["spam_score"], row["spam_flag"], row["dmarc_fail"], threshold))
                                        for row in rows[:PAGE]]))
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
        rating = spam_info(raw)
        self.result(dict({k: mail[k] for k in fields}, spam=spam_note(
                         rating["score"], rating["flag"], rating["dmarc_fail"], server.spam_threshold(),
                         rating["reasons"]), body=display_text(raw) or mail["body"],
                         html=html, archived=archived, images=inline_images(headers) if html else {},
                         account=account if online else mail["account"],
                         cc=str(headers.get("Cc", "")), reply=str(headers.get("Reply-To", "")),
                         reference=str(headers.get("Message-ID", "")), bcc=str(headers.get("Bcc", "")),
                         files=[item.name for item in items]))


def tls_self_test():
    """Certificate creation and one verified TLS request, so that the EXE is known to contain both."""
    data = web_cert.create("127.0.0.1")
    trusted = ssl.create_default_context(cadata=data["authority"])
    with Viewer(None, "127.0.0.1", 0, tls=web_cert.context(data)) as server:
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        try:
            client = HTTPSConnection(*server.server_address, timeout=10, context=trusted)
            try:
                client.request("GET", "/")
                return client.getresponse().status == 200
            finally:
                client.close()
        finally:
            server.shutdown()


def web_self_test():
    """Exercise the packaged HTTP handler before signing, without accessing any archive."""
    if not tls_self_test():
        return False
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


def serve_configured(data, archive):
    """For the Windows service: start the webmailer as set up in the program, or None if it is switched off."""
    data = Path(data)
    try:
        config = json.loads(unseal((data / "webzugriff.dat").read_bytes()))
    except (OSError, ValueError):
        return None
    if not (config.get("running") and config.get("shares")):
        return None
    host, port = config["host"], config["port"]
    auth = Auth(data / "websitzungen.json")
    auth.record = config.get("password")
    tls = None
    if not ipaddress.ip_address(host).is_loopback:
        tls = web_cert.context(web_cert.load_or_create(data / "webzertifikat.dat", host, seal, unseal))
    server = Viewer(archive, host, port, config["shares"], data / "webansicht.json", auth, tls)
    threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True).start()
    return server


def served_by_service():
    """True while the Windows service runs the webmailer (then the program must not start its own)."""
    try:
        import service_management
        info = service_management.service_info()
    except Exception:
        return False
    return info.own and info.state in ("Running", "StartPending") and info.web


class WebAccess:
    def __init__(self, root, archive, data):
        self.root, self.archive = root, archive
        self.path = data / "webzugriff.dat"
        self.caption = tk.StringVar(root, "Webzugriff …")
        self.server = self.window = None
        self.host, self.port, self.shares, self.running = "127.0.0.1", 8787, {}, False
        self.inactive = {}
        self.password = None
        self.auth = Auth(data / "websitzungen.json")
        self.certificate = data / "webzertifikat.dat"
        try:
            config = json.loads(unseal(self.path.read_bytes()))
            self.host, self.port = config["host"], config["port"]
            self.shares, self.running = config["shares"], config["running"]
            self.inactive = config.get("inactive", {})
            self.password = self.auth.record = config.get("password")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            messagebox.showwarning("Webzugriff", "Einstellungen nicht lesbar. Webzugriff bleibt aus.", parent=root)

    def save(self):
        data = dict(host=self.host, port=self.port, shares=self.shares, inactive=self.inactive, running=self.running,
                    password=self.password)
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
        tls = None
        if not ipaddress.ip_address(self.host).is_loopback:
            tls = web_cert.context(web_cert.load_or_create(self.certificate, self.host, seal, unseal))
        self.server = Viewer(self.archive, self.host, self.port, self.shares,
                             self.path.with_name("webansicht.json"), self.auth, tls)
        threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True).start()
        self.caption.set("Web aktiv …")

    def restore(self):
        if self.running and self.shares and served_by_service():
            self.caption.set("Webzugriff im Dienst")
            return
        if self.running and self.shares:
            try:
                self.start()
            except (ValueError, OSError) as exc:
                messagebox.showwarning("Webzugriff", f"Automatischer Start fehlgeschlagen.\n{exc}", parent=self.root)

    def yield_to_service(self):
        """The Windows service serves the webmailer: let go of the port, the service takes it over."""
        if self.server and self.running and served_by_service():
            self.stop()
            self.caption.set("Webzugriff im Dienst")

    def stop(self):
        # Application shutdown preserves the last explicit Start/Stop selection.
        if self.server:
            self.server.shares = {}
            self.server.shutdown()
            self.server.server_close()
            self.server = None
            self.caption.set("Webzugriff …")

    def set_password(self, password):
        self.password = self.auth.record = password_record(password)
        self.auth.clear()
        self.persist()

    def password_dialog(self, parent, done):
        win = tk.Toplevel(parent)
        win.title("Passwort für den Webzugriff")
        win.transient(parent)
        panel = ttk.Frame(win, padding=16)
        panel.pack()
        entries = []
        for row, label in enumerate(("Neues Passwort", "Wiederholen")):
            ttk.Label(panel, text=label).grid(row=row, column=0, sticky="w", padx=6)
            entry = ttk.Entry(panel, width=30, show="*")
            entry.grid(row=row, column=1, pady=3)
            entries.append(entry)
        ttk.Label(panel, text="Mindestens 8 Zeichen. Alle Geräte müssen sich danach neu anmelden.").grid(
            columnspan=2, pady=10)

        def store(_=None):
            first, second = entries[0].get(), entries[1].get()
            if not 8 <= len(first) <= 200 or first != second:
                messagebox.showerror("Passwort", "Mindestens 8 Zeichen, zweimal gleich eingeben.", parent=win)
                return
            self.set_password(first)
            win.destroy()
            done()

        ttk.Button(panel, text="Speichern", command=store).grid(columnspan=2)
        win.bind("<Return>", store)
        entries[0].focus_set()
        win.grab_set()

    def export_authority(self, parent, host):
        try:
            if ipaddress.ip_address(host).is_loopback:
                raise ValueError("Bitte zuerst die Netzwerkadresse wählen, nicht 127.0.0.1.")
            data = web_cert.load_or_create(self.certificate, host, seal, unseal)
            path = filedialog.asksaveasfilename(parent=parent, title="Zertifikat speichern",
                                                defaultextension=".crt", initialfile="SuperNMail-CA.crt",
                                                filetypes=[("Zertifikat", "*.crt")])
            if path:
                Path(path).write_text(data["authority"], encoding="ascii")
        except (ValueError, OSError) as exc:
            messagebox.showerror("Zertifikat", str(exc), parent=parent)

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
        ttk.Label(panel, text="Postfächer für den Webzugriff auswählen", font=(FONT["family"], 12, "bold")).pack(anchor="w")
        ttk.Label(panel, text="Im Netz ist der Webzugriff verschlüsselt (HTTPS) und verlangt ein Passwort.\n"
                  "Nur auf diesem PC (127.0.0.1) geht es auch ohne. Nur im vertrauten LAN nutzen.").pack(anchor="w", pady=6)
        security = ttk.Frame(panel)
        security.pack(fill="x", pady=(0, 4))
        status = ttk.Label(security)
        status.pack(side="left", padx=(0, 8))

        def password_state():
            status.configure(text="Passwort: festgelegt" if self.password else "Passwort: noch keines")

        def sign_out():
            self.auth.clear()
            messagebox.showinfo("Webzugriff", "Alle Geräte sind abgemeldet.", parent=win)

        ttk.Button(security, text="Passwort festlegen …",
                   command=lambda: self.password_dialog(win, password_state)).pack(side="left")
        ttk.Button(security, text="Alle Geräte abmelden", command=sign_out).pack(side="left", padx=6)
        password_state()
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
        ttk.Button(panel, text="Zertifikat speichern …",
                   command=lambda: self.export_authority(win, host.get())).pack(side="right", padx=8)
        update()
