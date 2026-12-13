"""Optional, read-only LAN viewer for the running desktop archive."""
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import ttk, messagebox
from urllib.parse import parse_qs, quote, urlsplit

from archive import attachments_from, display_text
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

    def __init__(self, archive, host, port):
        if not local(host):
            raise ValueError("Bitte eine private IPv4-Adresse wählen.")
        self.archive = archive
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
        except (ConnectionError, TimeoutError):
            return
        except (ValueError, KeyError, IndexError):
            self.reply(400)
        except Exception:
            self.reply(500)

    def dispatch(self):
        server = self.server
        if self.headers.get("Host") != server.authority:
            return self.reply(403)
        url = urlsplit(self.path)
        if url.path in ASSETS:
            name, mime = ASSETS[url.path]
            return self.reply(200, FILES[name], mime + "; charset=utf-8")
        if url.path == "/logo.png":
            return self.reply(200, png_logo(64), "image/png")
        if not secrets.compare_digest(self.headers.get("Authorization", "").encode(), ("Bearer " + server.code).encode()):
            return self.reply(401)
        archive = server.archive
        args = {k: v[0] for k, v in parse_qs(url.query, max_num_fields=10).items()}
        if url.path == "/tree":
            return self.result([dict(key=k, name=a.user, host=a.host, folders=f)
                                for k, a, f in archive.folder_tree()])
        if url.path == "/list":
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
            rows = archive.find_mails(query, offset, PAGE + 1, account, args.get("folder"),
                                      "date" if order == "old" else order, order in ("date", "size"))
            fields = ("key", "sender", "subject", "sent", "has_attachments", "size")
            return self.result(dict(more=len(rows) > PAGE, rows=[{k: row[k] for k in fields} for row in rows[:PAGE]]))
        if url.path not in ("/mail", "/file", "/eml"):
            return self.reply(404)
        key = args["key"]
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
        mail = archive.get_mail(key)
        if not mail:
            return self.reply(404)
        fields = ("sender", "recipient", "subject", "sent", "folder", "user", "size", "mail_id")
        self.result(dict({k: mail[k] for k in fields}, body=display_text(raw) or mail["body"],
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
        ttk.Label(panel, text="Alle Konten und Anhänge zum Lesen freigeben\n"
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
                    self.server = Viewer(self.archive, host.get(), int(port.get()))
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
