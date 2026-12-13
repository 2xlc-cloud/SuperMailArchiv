import json
import tempfile
import threading
import unittest
from unittest.mock import patch
from contextlib import closing
from email.message import EmailMessage
from http.client import HTTPConnection

import archive
from archive_set import ArchiveSet
from web_access import Viewer, local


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
        self.server = Viewer(data, "127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, path, status=200, auth=True, host=None):
        with closing(HTTPConnection(*self.server.server_address, timeout=5)) as client:
            headers = {"Host": host or self.server.authority}
            if auth:
                headers["Authorization"] = "Bearer " + self.server.code
            client.request("GET", path, headers=headers)
            response = client.getresponse()
            self.assertEqual(response.status, status, path)
            body = response.read()
            return json.loads(body) if response.getheader("Content-Type") == "application/json" else body

    def test_web_files_survive_runtime_cleanup(self):
        with patch("web_access.__file__", r"C:\missing-runtime\web_access.py"):
            self.assertIn(b'id="login"', self.get("/", auth=False))
            self.assertIn(b"openMail", self.get("/app.js", auth=False))
            self.assertIn(b"#login", self.get("/style.css", auth=False))

    def test_access(self):
        self.assertFalse(local("8.8.8.8"))
        self.assertTrue(local("192.168.1.7"))
        for path in ("/", "/app.js", "/style.css", "/logo.png"):
            self.assertTrue(self.get(path, auth=False))
        for path in ("/tree", "/list", "/file", "/eml", "/mail"):
            self.get(path, 401, auth=False)
        self.get("/tree", 403, host="example.org")
        self.get("/mail?key=../Konto-1:1", 400)
        self.get("/list?account=../Konto-1%231", 400)
        self.get("/list?offset=-1", 400)
        self.get("/mail?key=Konto-1:55", 404)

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
        self.assertEqual(mail["files"], ["Grüße.txt"])
        self.assertIn("Testtext", mail["body"])
        self.assertEqual(self.get("/eml?key=Konto-1:1"), self.raw)
        self.assertEqual(self.get("/file?key=Konto-1:1&index=0"), b"Anhang")
        self.get("/file?key=Konto-1:1&index=-1", 400)
