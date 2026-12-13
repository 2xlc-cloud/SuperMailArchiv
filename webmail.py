"""Live IMAP/SMTP access. Connection settings are supplied only by the desktop."""
import base64
import imaplib
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from archive import LIST_LINE, _connect_imap, mailbox_argument, parse_folder_list, safe_parse_mail


class MailError(Exception):
    """Messages suitable for display without leaking credentials or server responses."""


def checked(response):
    status, data = response
    if status != "OK":
        raise MailError("IMAP-Anfrage abgelehnt. Ordner und Berechtigungen prüfen.")
    return data


def number(meta, name):
    match = re.search(rb"\b" + name + rb" (\d+)", meta, re.I)
    return int(match[1]) if match else 0


def select(client, folder, write=False):
    checked(client.select(mailbox_argument(folder), readonly=not write))
    value = client.response("UIDVALIDITY")[1][0]
    if not value:
        raise MailError("Der Server liefert keine Ordnerkennung.")
    return int(value)


def selected_uids(client, folder, keys, write=False):
    """The IMAP numbers of the message keys, which all belong to the folder's current state."""
    if not isinstance(keys, list) or not 0 < len(keys) <= 200 or not all(
            isinstance(key, str) and re.fullmatch(r"[0-9]{1,10}:[0-9]{1,10}", key) for key in keys):
        raise ValueError
    validity = select(client, folder, write)
    if any(int(key.split(":")[0]) != validity for key in keys):
        raise MailError("Der Ordner hat sich geändert. Bitte aktualisieren.")
    return [key.split(":")[1] for key in keys]


def selected_uid(client, folder, key, write=False):
    return selected_uids(client, folder, [key], write)[0]


def folders(client):
    return parse_folder_list(checked(client.list()))


def special_folder(client, role):
    """The folder for sent copies or drafts: the one the server marks, else the one highest in the tree."""
    data = checked(client.list())
    flag = {"sent": rb"\sent", "drafts": rb"\drafts"}[role]
    marked = []
    for item in data:
        match = LIST_LINE.match(item[0] if isinstance(item, tuple) else item or b"")
        if match and flag in match["flags"].lower().split():
            marked.append(item)
    # Alphabetical order alone would prefer e.g. "Alt/Gesendet" over "Sent".
    candidates = [f for f in parse_folder_list(marked) if f[2] == role] or [
        f for f in parse_folder_list(data) if f[2] == role]
    return min(candidates, key=lambda f: f[0].count(f[1]) if f[1] else 0)[0] if candidates else None


def quota(client):
    if "QUOTA" in client.capabilities:
        try:
            data = checked(client.getquotaroot("INBOX"))[1]
            for line in data:
                match = re.search(rb"\bSTORAGE (\d+) (\d+)", line or b"", re.I)
                if match and int(match[2]):
                    return [int(match[1]), int(match[2])]
        except (imaplib.IMAP4.error, MailError):
            pass
    return None


def fetch_parts(data):
    # IMAP servers may put FLAGS or UID after the literal.
    for i, item in enumerate(data):
        if isinstance(item, tuple):
            meta, raw = item
            if i + 1 < len(data) and isinstance(data[i + 1], bytes):
                meta += b" " + data[i + 1]
            yield meta, raw


def list_page(client, args, limit):
    validity = select(client, args["folder"])
    start = int(args.get("offset", 0))
    query = args.get("q", "").strip()
    if start < 0 or len(query) > 250 or any(ch in query for ch in "\r\n\0"):
        raise ValueError
    criteria = ["UNDELETED"]
    for key in ("unseen", "flagged"):
        if args.get(key) == "1":
            criteria.append(key.upper())
    if query:
        criteria.append("TEXT")
        client.literal = query.encode("utf8")
    sort = args.get("sort", "date")
    if "SORT" in client.capabilities:
        order = {"date": "REVERSE DATE", "old": "DATE", "sender": "FROM",
                 "subject": "SUBJECT", "size": "REVERSE SIZE"}[sort]
        data = checked(client.uid("SORT", "(" + order + ")", "UTF-8", *criteria))
        ids = data[0].split()
    else:
        data = checked(client.uid("SEARCH", "CHARSET", "UTF-8", *criteria) if query
                       else client.uid("SEARCH", None, *criteria))
        ids = sorted(data[0].split(), key=int, reverse=sort != "old")
    page = [int(i) for i in ids[start:start + limit]]
    rows = {}
    if page:
        fields = "(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS (DATE FROM TO SUBJECT CONTENT-TYPE)])"
        for meta, raw in fetch_parts(checked(client.uid("FETCH", ",".join(map(str, page)), fields))):
            uid = number(meta, b"UID")
            flags = imaplib.ParseFlags(meta.lower().replace(b"flags (", b"FLAGS ("))
            sender, recipient, subject, sent, _ = safe_parse_mail(raw, 0)
            rows[uid] = dict(key=f"{validity}:{uid}", sender=sender, recipient=recipient, subject=subject,
                             sent=sent, size=number(meta, b"RFC822\\.SIZE"), unread=b"\\seen" not in flags,
                             flagged=b"\\flagged" in flags, has_attachments=b"multipart/mixed" in raw.lower())
    return dict(total=len(ids), more=start + limit < len(ids), rows=[rows[i] for i in page if i in rows])


def compose(sender, data, draft):
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = Address(addr_spec=sender)
    recipients = []
    for field_name in ("To", "Cc", "Bcc"):
        value = data.get(field_name.lower(), "").strip()
        if value:
            message[field_name] = value
            header = message[field_name]
            if header.defects or any(not a.domain or not a.username for a in header.addresses):
                raise MailError("Bitte Empfängeradressen prüfen.")
            recipients.extend(a.addr_spec for a in header.addresses)
    if not draft:
        if not recipients:
            raise MailError("Mindestens eine Empfängeradresse ist erforderlich.")
        del message["Bcc"]
    message["Subject"] = data["subject"]
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    if data.get("reference"):
        message["In-Reply-To"] = message["References"] = data["reference"]
    message.set_content(data["body"], cte="quoted-printable")
    for item in data.get("files", []):
        message.add_attachment(base64.b64decode(item["data"], validate=True), maintype="application",
                               subtype="octet-stream", filename=item["name"])
    return message.as_bytes(), list(dict.fromkeys(recipients))


@dataclass(frozen=True)
class Mailbox:
    account: object
    password: str = field(repr=False)
    host: str
    port: int
    sender: str
    smtp_user: str
    smtp_password: str = field(repr=False)

    def connect(self):
        try:
            return _connect_imap(self.account, self.password)
        except (OSError, ValueError, imaplib.IMAP4.error):
            raise MailError("IMAP-Anmeldung fehlgeschlagen. Konto und Verbindung am PC prüfen.") from None

    def tree(self):
        with self.connect() as client:
            items = []
            for name, sep, role, _ in folders(client):
                count = unread = None
                try:
                    status, data = client.status(mailbox_argument(name), "(MESSAGES UNSEEN)")
                    if status == "OK" and data[0]:
                        count = number(data[0], b"MESSAGES")
                        unread = number(data[0], b"UNSEEN")
                except imaplib.IMAP4.error:
                    pass
                items.append([name, sep, role, count, unread])
            return dict(name=self.sender, folders=items, quota=quota(client), sortable="SORT" in client.capabilities,
                        movable="MOVE" in client.capabilities)

    def raw(self, folder, key):
        with self.connect() as client:
            uid = selected_uid(client, folder, key)
            data = checked(client.uid("FETCH", uid, "(UID BODY.PEEK[])"))
            for meta, raw in fetch_parts(data):
                if number(meta, b"UID") == int(uid):
                    return raw
        raise MailError("Nachricht nicht mehr vorhanden. Bitte aktualisieren.")

    def change(self, data):
        folder = data["folder"]
        with self.connect() as client:
            # One message ("key") or a selection ("keys"), handled with a single command.
            keys = data["keys"] if "keys" in data else [data["key"]]
            uid = ",".join(selected_uids(client, folder, keys, True))
            if data["action"] == "move":
                if "MOVE" not in client.capabilities:
                    raise MailError("Der Server unterstützt kein sicheres Verschieben (MOVE).")
                target = data["target"]
                if target == folder or not any(f[0] == target for f in folders(client)):
                    raise ValueError
                checked(client.uid("MOVE", uid, mailbox_argument(target)))
            else:
                flag = {"seen": r"(\Seen)", "star": r"(\Flagged)"}[data["action"]]
                checked(client.uid("STORE", uid, "+FLAGS.SILENT" if data["value"] else "-FLAGS.SILENT", flag))
        return {}

    def save_copy(self, raw, role):
        with self.connect() as client:
            target = special_folder(client, role)
            if not target:
                raise MailError("Passender IMAP-Ordner fehlt.")
            flags = r"(\Draft \Seen)" if role == "drafts" else r"(\Seen)"
            checked(client.append(mailbox_argument(target), flags, None, raw))

    def submit(self, data):
        draft = data["action"] == "draft"
        raw, recipients = compose(self.sender, data, draft)
        if draft:
            self.save_copy(raw, "drafts")
            return dict(message="Als neuer IMAP-Entwurf gespeichert.")
        context = ssl.create_default_context()
        try:
            if self.port == 465:
                smtp = smtplib.SMTP_SSL(self.host, self.port, timeout=30, context=context)
            else:
                smtp = smtplib.SMTP(self.host, self.port, timeout=30)
            try:
                if self.port != 465:
                    smtp.starttls(context=context)
                smtp.login(self.smtp_user, self.smtp_password)
                failures = smtp.sendmail(self.sender, recipients, raw)
            finally:
                smtp.close()
        except smtplib.SMTPAuthenticationError:
            raise MailError("SMTP-Anmeldung fehlgeschlagen. Zugangsdaten am PC prüfen.") from None
        except smtplib.SMTPRecipientsRefused:
            raise MailError("Der SMTP-Server hat alle Empfänger abgelehnt.") from None
        except (OSError, smtplib.SMTPException):
            raise MailError("SMTP-Versand nicht bestätigt. Vor erneutem Versand das Postfach prüfen.") from None
        result = "Vom SMTP-Server angenommen."
        if failures:
            result += " Abgewiesen wurden " + ", ".join(failures)
        if data.get("copy"):
            try:
                self.save_copy(raw, "sent")
            except Exception:
                result += " Die Kopie in Gesendet konnte nicht gespeichert werden."
        return dict(message=result)
