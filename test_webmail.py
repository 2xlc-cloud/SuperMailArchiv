import json
import unittest
from contextlib import closing
from email import policy
from email.parser import BytesParser
from http.client import HTTPConnection
from unittest.mock import MagicMock, patch

import archive
import webmail
import test_web_access

RAW = (b'From: Anna <anna@example.org>\r\nTo: ben@example.org\r\nSubject: Projekt\r\n'
       b'Date: Wed, 9 Dec 2026 10:23:00 +0100\r\nMessage-ID: <test@example.org>\r\n\r\nHallo Ben')
DATA = dict(action="send", to="Anna <anna@example.org>", cc="team@example.org", bcc="blind@example.org",
            subject="Anfrage", body="Hallo", files=[dict(name="gruss.txt", data="YWJj")], copy=True)


def mailbox():
    return webmail.Mailbox(archive.Account("imap.example.org", 993, "ben"), "private",
                           "smtp.example.org", 587, "ben@example.org", "ben", "secret")


def fake_client():
    c = MagicMock()
    c.__enter__.return_value = c
    c.capabilities = ("MOVE", "SORT")
    c.list.return_value = "OK", [b'() "/" INBOX', b'(\\Sent) "/" Sent', b'(\\Drafts) "/" Drafts',
                                 b'(\\Trash) "/" Trash']
    c.status.return_value = "OK", [b'INBOX (MESSAGES 1 UNSEEN 1)']
    c.select.return_value = "OK", [b"1"]
    c.response.return_value = "UIDVALIDITY", [b"9"]
    c.append.return_value = "OK", [b"saved"]

    def uid(action, *args):
        if action in ("SORT", "SEARCH"):
            return "OK", [b"27"]
        if action == "FETCH":
            return "OK", [(b"1 (UID 27 FLAGS (\\Flagged) RFC822.SIZE 400 BODY[] {120}", RAW), b")"]
        return "OK", [None]
    c.uid.side_effect = uid
    return c


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_web_access.ViewerTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.server = self.fixture.server
        self.client = fake_client()
        patcher = patch("webmail._connect_imap", return_value=self.client)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server.mailbox = mailbox()

    def post(self, data, status=200, auth=True):
        with closing(HTTPConnection(*self.server.server_address, timeout=5)) as http:
            headers = {"Content-Type": "application/json", "Origin": self.server.url[:-1]}
            if auth:
                headers["Authorization"] = "Bearer " + self.server.code
            http.request("POST", "/action", json.dumps(data), headers)
            response = http.getresponse()
            self.assertEqual(response.status, status)
            return response.read()

    def test_isolation(self):
        self.assertEqual(self.fixture.get("/list")["total"], 44)
        self.assertEqual(self.fixture.get("/list?attach=1&since=1800000000")["total"], 0)
        self.assertEqual(self.fixture.get("/profile"), {"sender": "ben@example.org"})
        self.post(DATA, 401, auth=False)
        self.server.mailbox = None
        self.fixture.get("/tree?live=1", 403)
        self.post(DATA, 403)
        self.client.uid.assert_not_called()

    def test_live(self):
        get = self.fixture.get
        self.assertEqual(get("/tree?live=1")["folders"][0][-1], 1)
        m = get("/list?live=1&folder=INBOX&unseen=1&q=Projekt")["rows"][0]
        self.assertTrue(m["unread"] and m["flagged"])
        self.assertEqual(m["key"], "9:27")
        self.assertEqual(m["size"], 400)
        self.assertEqual(get("/mail?live=1&folder=INBOX&key=9:27")["body"], "Hallo Ben")
        self.assertEqual(get("/eml?live=1&folder=INBOX&key=9:27"), RAW)
        data = dict(key="9:27", folder="INBOX", value=True)
        self.post(dict(data, action="seen"))
        self.client.uid.assert_called_with("STORE", "27", "+FLAGS.SILENT", r"(\Seen)")
        self.post(dict(data, action="move", target="Trash"))
        self.client.uid.assert_called_with("MOVE", "27", '"Trash"')
        self.client.uid.reset_mock()
        self.post(dict(data, action="move", target="Trash", key="8:27"), 422)
        self.client.uid.assert_not_called()

    @patch("webmail.smtplib.SMTP")
    def test_smtp(self, smtp):
        self.post(DATA)
        server = smtp.return_value
        server.starttls.assert_called_once()
        server.login.assert_called_once_with("ben", "secret")
        sender, recipients, raw = server.sendmail.call_args.args
        self.assertEqual(sender, "ben@example.org")
        self.assertIn("blind@example.org", recipients)
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        self.assertNotIn("Bcc", msg)
        self.assertEqual(next(msg.iter_attachments()).get_payload(decode=True), b"abc")
        self.client.append.assert_called_once_with('"Sent"', r"(\Seen)", None, raw)

    @patch("webmail.smtplib.SMTP")
    def test_draft(self, smtp):
        self.post(dict(DATA, action="draft"))
        self.assertEqual(self.client.append.call_args.args[0], '"Drafts"')
        self.assertIn(b"Bcc: blind@example.org", self.client.append.call_args.args[3])
        self.post(dict(DATA, subject="Hi\r\nCc: other@example.org"), 400)
        smtp.assert_not_called()
