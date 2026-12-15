import json
import socket
import sqlite3
import ssl
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch
from contextlib import closing
from email.message import EmailMessage
from http.client import HTTPConnection
from pathlib import Path

import archive
from archive_set import ArchiveSet
from web_access import Viewer, local, identity, WebAccess
from web_prefs import Preferences
from web_auth import Auth, password_record
import web_cert


class ViewerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        data = ArchiveSet(folder.name)
        message = EmailMessage()
        message.set_content("Testtext <script>test</script>")
        message.add_attachment(b"Anhang", maintype="text", subtype="plain", filename="Grüße.txt")
        self.raw = message.as_bytes()
        for user in ("Anna", "Ben"):
            key = data.save_account(archive.Account("example.org", 993, user))
            path, account = data.account_place(key)
            with closing(archive.connect(path)) as db, db:
                for i in range(22):
                    db.execute("""INSERT INTO mails
                        (mail_id,account_id,folder,validity,uid,sender,recipient,subject,sent,body,raw,has_attachments)
                        VALUES (?,?,?,1,?,'Tom',?,?,?,?,?,1)""",
                        (str(i), account, "Archiv" if i else "INBOX", i, user, f"Rechnung {i}",
                         1700000000 + i, "Testtext", self.raw))
        self.keys = {a.user: identity(data, k, a) for k, a in data.saved_accounts().items()}
        self.server = Viewer(data, "127.0.0.1", 0, {k: {} for k in self.keys.values()})
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, path, status=200, host=None):
        with closing(HTTPConnection(*self.server.server_address, timeout=5)) as client:
            headers = {"Host": host or self.server.authority}
            client.request("GET", path, headers=headers)
            response = client.getresponse()
            self.assertEqual(response.status, status, path)
            body = response.read()
            return json.loads(body) if response.getheader("Content-Type") == "application/json" else body

    def test_shared_view_settings(self):
        def post(body, status=200, origin=True):
            with closing(HTTPConnection(*self.server.server_address, timeout=5)) as client:
                headers = {"Content-Type": "application/json",
                           "Origin": self.server.url[:-1] if origin else "http://example.org"}
                client.request("POST", "/prefs", json.dumps(body), headers)
                self.assertEqual(client.getresponse().status, status, body)

        picture = "data:image/png;base64,iVBORw0KGgo="
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "webansicht.json"
            self.server.preferences = Preferences(path)
            self.assertEqual(self.get("/prefs"), {})
            post({"theme": "Sand", "avatar.anna@example.org": picture})
            post({"size": "17"})
            post({"theme": "Moos"}, 403, origin=False)
            for bad in ({"password": "x"}, {"theme": 1}, {"avatar.a": "https://example.org/x.png"}, []):
                post(bad, 400)
            expected = {"theme": "Sand", "size": "17", "avatar.anna@example.org": picture}
            self.assertEqual(self.get("/prefs"), expected)
            self.assertEqual(Preferences(path).read(), expected)
        self.server.shares = {}
        self.get("/prefs", 403)

    def send(self, method, path, body=None, cookie=""):
        with closing(HTTPConnection(*self.server.server_address, timeout=10)) as client:
            headers = {"Cookie": cookie}
            if method == "POST":
                headers.update({"Content-Type": "application/json", "Origin": self.server.url[:-1]})
            client.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            return response.status, response.getheader("Set-Cookie"), response.read()

    def test_password(self):
        data = ["/profile", "/tree", "/list", "/prefs", "/mail?key=Konto-1:1", "/file?key=Konto-1:1&index=0",
                "/eml?key=Konto-1:1", "/contacts", "/anything"]
        # Reachable from the network but no password yet: nothing is served.
        self.server.protected = True
        for path in data:
            status, _, body = self.send("GET", path)
            self.assertEqual((status, bool(body)), (401, True), path)
        for path in ("/", "/app.js", "/style.css", "/logo.png"):
            self.assertEqual(self.send("GET", path)[0], 200, path)
        self.server.auth.record = password_record("geheim-123")
        for path in data:
            self.assertEqual(self.send("GET", path)[0], 401, path)
        for path in ("/action", "/prefs"):
            self.assertEqual(self.send("POST", path, {"theme": "Sand"})[0], 401, path)
        self.assertEqual(self.send("POST", "/login", {"password": "falsch"})[0], 422)
        status, cookie, _ = self.send("POST", "/login", {"password": "geheim-123", "remember": True})
        self.assertEqual(status, 200)
        for flag in ("HttpOnly", "SameSite=Strict", "Max-Age="):
            self.assertIn(flag, cookie)
        session = cookie.split(";")[0]
        self.assertEqual(self.send("GET", "/profile", cookie=session)[0], 200)
        self.assertEqual(self.send("POST", "/logout", {}, session)[0], 200)
        self.assertEqual(self.send("GET", "/profile", cookie=session)[0], 401)
        _, cookie, _ = self.send("POST", "/login", {"password": "geheim-123"})
        self.assertNotIn("Max-Age", cookie)
        self.server.auth.record = password_record("anderes-123")
        self.assertEqual(self.send("GET", "/profile", cookie=cookie.split(";")[0])[0], 401)
        for _ in range(5):
            self.send("POST", "/login", {"password": "falsch"})
        status, _, body = self.send("POST", "/login", {"password": "anderes-123"})
        self.assertEqual(status, 422)
        self.assertIn("Versuche", body.decode())

    def test_sessions_survive_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            record = password_record("geheim-123")
            path = Path(folder) / "websitzungen.json"
            token = Auth(path, record).login("10.0.0.2", "geheim-123", True)
            self.assertNotIn(token, path.read_text())
            self.assertTrue(Auth(path, record).check(token))
            Auth(path, record).clear()
            self.assertFalse(Auth(path, record).check(token))

    def test_idle_session_ends(self):
        record = password_record("geheim-123")
        auth = Auth(None, record)
        token = auth.login("10.0.0.2", "geheim-123", True)
        self.assertTrue(auth.check(token))
        now = time.time()
        with patch("web_auth.time.time", return_value=now + 3500):
            self.assertTrue(auth.check(token))
            auth.touch(token)  # An action starts the hour again.
        with patch("web_auth.time.time", return_value=now + 3500 + 3500):
            self.assertTrue(auth.check(token))
        with patch("web_auth.time.time", return_value=now + 3500 + 3700):
            self.assertFalse(auth.check(token))
            auth.touch(token)  # Too late: an ended session does not come back.
            self.assertFalse(auth.check(token))

    def test_idle_time_is_chosen_in_webmailer(self):
        self.assertEqual(self.server.idle_seconds(), 3600)
        self.server.preferences.update({"idle": "15"})
        self.assertEqual(self.server.idle_seconds(), 900)
        self.server.preferences.update({"idle": "7"})  # Not one of the choices: back to one hour.
        self.assertEqual(self.server.idle_seconds(), 3600)
        self.server.preferences.update({"idle": "480"})
        auth = self.server.auth
        auth.record = password_record("geheim-123")
        token = auth.login("10.0.0.2", "geheim-123", False)
        with patch("web_auth.time.time", return_value=time.time() + 7 * 3600):
            self.assertTrue(auth.check(token))
        self.server.preferences.update({"idle": "5"})
        with patch("web_auth.time.time", return_value=time.time() + 600):
            self.assertFalse(auth.check(token))

    def test_alive_and_auth(self):
        self.server.auth.record = password_record("geheim-123")
        _, cookie, _ = self.send("POST", "/login", {"password": "geheim-123"})
        session = cookie.split(";")[0]
        self.assertEqual(self.send("POST", "/alive", {}, session)[0], 200)
        self.assertEqual(self.send("POST", "/alive", {})[0], 401)
        status, _, body = self.send("GET", "/auth", cookie=session)
        self.assertEqual((status, json.loads(body)), (200, {"login": True}))

    def test_https(self):
        data = web_cert.create("192.168.7.9")
        authority = ssl.create_default_context(cadata=data["authority"])
        server = Viewer(None, "127.0.0.1", 0, tls=web_cert.context(data))
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertTrue(server.url.startswith("https://"))
        for name in ("192.168.7.9", "127.0.0.1", "localhost"):
            with socket.create_connection(server.server_address, 10) as raw:
                with authority.wrap_socket(raw, server_hostname=name) as secure:
                    secure.sendall(f"GET / HTTP/1.0\r\nHost: {server.authority}\r\n\r\n".encode())
                    self.assertIn(b"200 OK", secure.recv(100))
        with closing(HTTPConnection(*server.server_address, timeout=10)) as client:
            client.request("GET", "/")
            response = client.getresponse()
            self.assertEqual((response.status, response.getheader("Location")), (301, server.url))

    def test_web_files_survive_runtime_cleanup(self):
        with patch("web_access.__file__", r"C:\missing-runtime\web_access.py"):
            self.assertIn(b'id="accounts"', self.get("/"))
            self.assertIn(b"openMail", self.get("/app.js"))
            self.assertIn(b"#reader", self.get("/style.css"))

    def test_access(self):
        self.assertFalse(local("8.8.8.8"))
        self.assertTrue(local("192.168.1.7"))
        for path in ("/", "/app.js", "/style.css", "/logo.png"):
            self.assertTrue(self.get(path))
        self.assertNotIn(b"Zugangscode", self.get("/"))
        self.assertTrue(self.get("/tree"))
        self.get("/tree", 403, host="example.org")
        self.get("/mail?key=../Konto-1:1", 400)
        self.get("/list?account=../Konto-1%231", 400)
        self.get("/list?offset=-1", 400)
        self.get("/mail?key=Konto-1:55", 404)

    def test_revocation(self):
        self.server.shares = {self.keys["Anna"]: {}}
        self.assertEqual(self.get("/list")["total"], 22)
        self.assertEqual(self.get("/list?q=Ben")["total"], 0)
        self.assertEqual([a["name"] for a in self.get("/tree")], ["Anna"])
        self.assertEqual(len(self.get("/profile")), 1)
        self.get("/list?account=Konto-2%231", 403)
        for endpoint in ("mail", "file", "eml"):
            self.get("/" + endpoint + "?key=Konto-2:1&index=0", 404)
        self.server.shares = {}
        self.get("/list", 403)
        self.get("/tree", 403)
        self.assertEqual(self.get("/profile"), [])

    def test_persistent_selection(self):
        root = tk.Tcl()
        data = self.server.archive
        config = WebAccess(root, data, data.folder)
        self.assertFalse(config.running)
        self.assertFalse(config.shares)
        config.shares = {self.keys["Ben"]: {"password": "smtp-only-override"}}
        config.running = True
        config.save()
        self.assertNotIn(b"smtp-only-override", config.path.read_bytes())
        restored = WebAccess(root, data, data.folder)
        self.assertEqual(restored.shares, config.shares)
        self.assertTrue(restored.running)
        restored.prune({})
        self.assertFalse(WebAccess(root, data, data.folder).running)

    def test_removed_account_in_same_file(self):
        data = self.server.archive
        data.save_account(archive.Account("example.org", 993, "Neu"), "Konto-1#1")
        self.get("/mail?key=Konto-1:1", 404)
        self.assertEqual(self.get("/list")["total"], 22)
        self.assertEqual([a["name"] for a in self.get("/profile")], ["Ben"])

    def test_html_images(self):
        message = EmailMessage()
        message.set_content('<img src="cid:Logo@example.org">', subtype="html")
        message.add_related(b"logo", maintype="image", subtype="png", cid="<Logo@example.org>")
        message.add_related(b"<svg/>", maintype="image", subtype="svg+xml", cid="<unsafe>")
        message.add_related(b"attachment", maintype="image", subtype="jpeg")
        with patch.object(self.server.archive, "shared_mail") as shared:
            shared.return_value = dict.fromkeys(
                "sender recipient subject sent folder user size mail_id body account".split(), "")
            shared.return_value["raw"] = message.as_bytes()
            mail = self.get("/mail?key=Konto-1:1")
        self.assertIn("cid:Logo@example.org", mail["html"])
        self.assertEqual(mail["images"], {"logo@example.org": "data:image/png;base64,bG9nbw=="})

    def test_live_archive_status(self):
        key = "Konto-1#1"
        url = "/mail?live=1&account=Konto-1%231&folder=Archiv&key=1:1"
        with patch("web_access.shared_accounts") as shared:
            from types import SimpleNamespace
            box = SimpleNamespace(sender="Anna", raw=lambda folder, uid: self.raw)
            shared.return_value = ({key: object()}, {key: box})
            self.assertIs(self.get(url)["archived"], True)
            self.assertIs(self.get(url.replace("Archiv", "INBOX"))["archived"], False)
            self.assertIs(self.get(url.replace("1:1", "2:1"))["archived"], False)
            self.assertIs(self.get(url.replace("1:1", "1:99"))["archived"], False)
            with patch.object(self.server.archive, "is_archived", side_effect=sqlite3.OperationalError):
                self.assertIsNone(self.get(url)["archived"])

    def test_archive(self):
        self.assertEqual(len(self.get("/tree")), 2)
        page = self.get("/list")
        self.assertEqual(len(page["rows"]), 40)
        self.assertTrue(page["more"])
        self.assertEqual(len(self.get("/list?offset=40")["rows"]), 4)
        self.assertFalse(self.get("/list?q=missing")["rows"])
        rows = self.get("/list?q=Rechnung&account=Konto-1%231&folder=INBOX")["rows"]
        self.assertEqual([r["key"] for r in rows], ["Konto-1:1"])
        mail = self.get("/mail?key=Konto-1:1")
        self.assertIs(mail["archived"], True)
        self.assertEqual(mail["files"], ["Grüße.txt"])
        self.assertIn("Testtext", mail["body"])
        self.assertEqual(self.get("/eml?key=Konto-1:1"), self.raw)
        self.assertEqual(self.get("/file?key=Konto-1:1&index=0"), b"Anhang")
        self.get("/file?key=Konto-1:1&index=-1", 400)
