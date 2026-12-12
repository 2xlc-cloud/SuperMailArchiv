"""Pushover message when the automatic sync fails.

As in ansible-lab: a webhook address receives title and text as JSON. The address is secret and is stored with
Windows DPAPI for the current user. Reported are the first failure, a changed reason and the recovery.
"""
import errno
import json
import re
import socket
import ssl
from pathlib import Path
from urllib import error, parse, request

from app_info import APP_NAME, VERSION_TEXT
from protection import seal, unseal

URL_FILE = "pushover.dat"
STATE_FILE = "pushover-stand.txt"
MAX_LINES = 8


def load_url(folder):
    try:
        return unseal((Path(folder) / URL_FILE).read_bytes()).decode("utf-8")
    except FileNotFoundError:
        return ""


def validate_url(url):
    parts = parse.urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.netloc or any(c.isspace() for c in url):
        raise ValueError("Bitte eine gültige Webhook-Adresse angeben (https://…).")


def save_url(folder, url):
    """Store the address; an empty one removes it and with it the messages."""
    path = Path(folder) / URL_FILE
    if not url:
        path.unlink(missing_ok=True)
        (Path(folder) / STATE_FILE).unlink(missing_ok=True)
        return
    validate_url(url)
    path.write_bytes(seal(url.encode("utf-8")))


def title(kind):
    return f"{APP_NAME} {kind}: {socket.gethostname()}"


def send(url, subject, body, timeout=20):
    """Post the message. Error texts never contain the address."""
    validate_url(url)
    post = request.Request(url, data=json.dumps({"title": subject, "body": body}).encode("utf-8"),
                           headers={"Content-Type": "application/json", "User-Agent": f"{APP_NAME}/{VERSION_TEXT}"},
                           method="POST")
    try:
        with request.urlopen(post, timeout=timeout) as response:
            response.read()
    except error.HTTPError as problem:
        raise RuntimeError(f"Webhook fehlgeschlagen (HTTP {problem.code}).") from None
    except Exception as problem:
        raise RuntimeError(f"Webhook nicht erreichbar ({type(problem).__name__}).") from None


def describe(exception, host):
    """Short understandable text for the common cases of a failed account."""
    text = str(exception) or type(exception).__name__
    if getattr(exception, "errno", None) == errno.ENOSPC or getattr(exception, "winerror", None) == 112 \
            or "disk is full" in text:
        return "Kein Speicherplatz für das Archiv."
    if isinstance(exception, ssl.SSLCertVerificationError):
        return f"Zertifikat ungültig oder abgelaufen ({host})."
    if isinstance(exception, (socket.gaierror, TimeoutError, ConnectionError, ssl.SSLError)) \
            or type(exception).__name__ == "abort":  # imaplib.IMAP4.abort
        return f"Server nicht erreichbar ({host}). Netzwerk und Server prüfen."
    return text[:200]


def build_body(problems):
    lines = problems[:MAX_LINES]
    if len(problems) > MAX_LINES:
        lines.append(f"+{len(problems) - MAX_LINES} weitere Konten")
    return "\n".join(lines)


def report(folder, problems):
    """Report the result of an automatic sync; problems is empty on success.

    Returns a text for the status line, or "" if there was nothing to send. Never raises.
    """
    try:
        url = load_url(folder)
        if not url:
            return ""
        state = Path(folder) / STATE_FILE
        last = state.read_text(encoding="utf-8") if state.exists() else ""
        body = build_body(list(problems))
        reason = re.sub(r"\d+", "#", body)
        if reason == last:
            return ""
        if problems:
            send(url, title("Fehler"), body)
        else:
            send(url, title("OK"), "Der automatische Abruf läuft wieder.")
        state.write_text(reason, encoding="utf-8")
        return "Pushover-Meldung gesendet"
    except Exception as problem:  # None of these texts contains the address.
        return f"Pushover-Meldung fehlgeschlagen: {problem}"
