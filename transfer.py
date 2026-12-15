"""Export and import of everything: settings, archives and the program itself, in one ZIP file.

Saved passwords are bound to the Windows user (DPAPI) and would be useless on another PC. In the export they
are therefore locked with a password chosen for the export (PBKDF2, a keystream from HMAC-SHA256 and an HMAC
tag) and put back under the protection of the importing Windows user. The mails themselves are not encrypted.
"""
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

import maintenance
from app_info import APP_NAME, VERSION_TEXT
from archive_set import account_files
from protection import seal, unseal

MAGIC = b"SNX1"
ROUNDS = 600_000
FORMAT = 1
CHUNK = 8 * 1024 * 1024
MANIFEST = "manifest.json"
PENDING = "import-ausstehend.json"
MARKER = "import.marker"
PLAIN = ("einstellungen.json", "webansicht.json")
SEALED = ("webzugriff.dat", "webzertifikat.dat", "pushover.dat")
PROGRAM = "SuperNMail.exe"


class WrongPassword(ValueError):
    pass


class Vault:
    """Locks small secrets under a password. One key per export; every item has its own nonce."""

    def __init__(self, password, salt=None):
        self.salt = salt or os.urandom(16)
        key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), self.salt, ROUNDS, 64)
        self.encryption, self.authentication = key[:32], key[32:]

    def _stream(self, nonce, length):
        blocks, counter = bytearray(), 0
        while len(blocks) < length:
            blocks += hmac.new(self.encryption, nonce + counter.to_bytes(8, "big"), "sha256").digest()
            counter += 1
        return bytes(blocks[:length])

    def _mix(self, nonce, data):
        return (int.from_bytes(data, "big") ^ int.from_bytes(self._stream(nonce, len(data)), "big")).to_bytes(
            len(data), "big")

    def lock(self, data):
        nonce = os.urandom(16)
        body = self._mix(nonce, data)
        return MAGIC + nonce + body + hmac.new(self.authentication, MAGIC + nonce + body, "sha256").digest()

    def unlock(self, blob):
        if len(blob) < 52 or blob[:4] != MAGIC:
            raise ValueError("Unbekanntes Format.")
        nonce, body, tag = blob[4:20], blob[20:-32], blob[-32:]
        if not hmac.compare_digest(tag, hmac.new(self.authentication, MAGIC + nonce + body, "sha256").digest()):
            raise WrongPassword("Das Export-Passwort ist falsch (oder die Datei ist beschädigt).")
        return self._mix(nonce, body)


def _rewrap(path, convert):
    """Replace the protected account records of an archive file by convert(record)."""
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("SELECT id,protected FROM accounts").fetchall()
        for key, record in rows:
            db.execute("UPDATE accounts SET protected=? WHERE id=?", (convert(bytes(record)), key))
        db.commit()


def _add_file(archive, path, name, progress, cancel, label):
    info = zipfile.ZipInfo(name, time.localtime()[:6])
    info.compress_type = zipfile.ZIP_STORED
    size, done = max(Path(path).stat().st_size, 1), 0
    with open(path, "rb") as source, archive.open(info, "w", force_zip64=True) as target:
        while chunk := source.read(CHUNK):
            maintenance._raise_if_cancelled(cancel)
            target.write(chunk)
            done += len(chunk)
            if progress:
                progress(f"{label}: {100 * done // size} %")


def default_name(now=None):
    return f"{APP_NAME}-Export {(now or datetime.now()):%Y-%m-%d %H-%M}.zip"


def export_all(data, files, target, password, progress=None, cancel=None, program=None):
    """Write settings, all account files and the program into the ZIP file target. Returns its size."""
    data, target = Path(data), Path(target)
    if program is None and getattr(sys, "frozen", False):
        program = Path(sys.executable)
    sizes = [maintenance.file_size(p) + maintenance.file_size(f"{p}-wal") for p in files]
    needed = sum(sizes) + max(sizes, default=0) + (maintenance.file_size(program) if program else 0)
    if shutil.disk_usage(target.parent).free < needed:
        raise OSError(f"Zu wenig freier Speicher am Ziel: Der Export braucht etwa {needed // 1024 ** 2} MB.")
    vault = Vault(password)
    partial = target.with_name(target.name + ".teil")
    work = Path(tempfile.mkdtemp(prefix="export-", dir=target.parent))
    try:
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_STORED, allowZip64=True) as archive:
            names = []
            for name in PLAIN:
                if (data / name).is_file():
                    archive.writestr(f"Einstellungen/{name}", (data / name).read_bytes())
                    names.append(name)
            for name in SEALED:
                if (data / name).is_file():
                    try:
                        secret = unseal((data / name).read_bytes())
                    except OSError as error:
                        raise OSError(f"{name} lässt sich nicht entschlüsseln. Bitte unter dem Windows-Benutzer "
                                      "exportieren, der die App eingerichtet hat.") from error
                    archive.writestr(f"Einstellungen/{name}.x", vault.lock(secret))
                    names.append(name)
            for number, path in enumerate(files, 1):
                label = f"Datei {number} von {len(files)}"
                copy = work / Path(path).name
                with closing(maintenance._open(path)) as db:
                    maintenance._copy(db, copy, progress, cancel, f"{label} kopieren")
                _rewrap(copy, lambda record: vault.lock(unseal(record)))
                _add_file(archive, copy, f"Archiv/{copy.name}", progress, cancel, f"{label} packen")
                copy.unlink()
            if program:
                _add_file(archive, program, PROGRAM, progress, cancel, "Programm packen")
            archive.writestr(MANIFEST, json.dumps(dict(
                format=FORMAT, program=APP_NAME, version=VERSION_TEXT, created=datetime.now().isoformat(timespec="seconds"),
                salt=vault.salt.hex(), check=vault.lock(b"SuperNMail").hex(), settings=names,
                files=[Path(p).name for p in files], has_program=bool(program)), indent=1))
        os.replace(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return maintenance.file_size(target)


def read_manifest(source):
    try:
        with zipfile.ZipFile(source) as archive:
            manifest = json.loads(archive.read(MANIFEST))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as error:
        raise ValueError("Das ist keine Export-Datei von SuperNMail.") from error
    if manifest.get("format") != FORMAT or not isinstance(manifest.get("salt"), str):
        raise ValueError("Diese Export-Datei stammt von einer neueren Version. Bitte zuerst SuperNMail aktualisieren.")
    return manifest


def open_vault(manifest, password):
    vault = Vault(password, bytes.fromhex(manifest["salt"]))
    vault.unlock(bytes.fromhex(manifest["check"]))
    return vault


def stage_import(source, data, vault, progress=None, cancel=None):
    """Unpack the export into a new folder in the data folder and put the secrets under this user's protection.

    Returns (folder, number of account files). The program applies it at the next start (see apply_pending).
    """
    data, manifest = Path(data), read_manifest(source)
    staging = data / f"Import {datetime.now():%Y-%m-%d %H-%M-%S}"
    with zipfile.ZipFile(source) as archive:
        members = {item.filename: item for item in archive.infolist()}
        databases = [name for name in manifest["files"] if f"Archiv/{name}" in members]
        total = sum(members[f"Archiv/{name}"].file_size for name in databases)
        if shutil.disk_usage(data).free < 2 * total:
            raise OSError(f"Zu wenig freier Speicher: Der Import braucht etwa {2 * total // 1024 ** 2} MB.")
        (staging / "Einstellungen").mkdir(parents=True)
        try:
            for name in manifest["settings"]:
                if name in PLAIN:
                    (staging / "Einstellungen" / name).write_bytes(archive.read(f"Einstellungen/{name}"))
                else:
                    secret = vault.unlock(archive.read(f"Einstellungen/{name}.x"))
                    (staging / "Einstellungen" / name).write_bytes(seal(secret))
            for number, name in enumerate(databases, 1):
                target, done = staging / name, 0
                with archive.open(members[f"Archiv/{name}"]) as source_file, open(target, "wb") as out:
                    size = max(members[f"Archiv/{name}"].file_size, 1)
                    while chunk := source_file.read(CHUNK):
                        maintenance._raise_if_cancelled(cancel)
                        out.write(chunk)
                        done += len(chunk)
                        if progress:
                            progress(f"Datei {number} von {len(databases)} entpacken: {100 * done // size} %")
                if progress:
                    progress(f"Datei {number} von {len(databases)}: Passwörter übernehmen")
                _rewrap(target, lambda record: seal(vault.unlock(record)))
            (staging / MARKER).write_text(manifest["created"], encoding="utf-8")
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return staging, len(databases)


def schedule(data, staging):
    (Path(data) / PENDING).write_text(json.dumps({"staging": str(staging)}), encoding="utf-8")


def apply_pending(data):
    """At program start, before the settings are read: put the unpacked settings in place.

    The archive files are put in place by the usual restore (setting restore_from). Whatever was replaced
    stays in the folder "vor-Import <date>".
    """
    data = Path(data)
    try:
        staging = Path(json.loads((data / PENDING).read_text(encoding="utf-8"))["staging"])
        staged = staging / "Einstellungen"
        if not staged.is_dir():
            raise OSError
    except (OSError, ValueError, KeyError, TypeError):
        (data / PENDING).unlink(missing_ok=True)
        return None
    kept = data / f"vor-Import {datetime.now():%Y-%m-%d %H-%M-%S}"
    kept.mkdir()
    try:
        current = json.loads((data / "einstellungen.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        current = {}
    for name in PLAIN + SEALED + ("websitzungen.json",):
        if (data / name).exists():
            shutil.copy2(data / name, kept / name)
    for name in PLAIN + SEALED:
        if (staged / name).exists():
            os.replace(staged / name, data / name)
    (data / "websitzungen.json").unlink(missing_ok=True)  # Logins of this PC's browsers do not carry over.
    try:
        settings = json.loads((data / "einstellungen.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    # Where the archive lives is a matter of this PC; the files come in through the usual restore.
    settings.update(database=current.get("database", ""), restore_from=str(staging), last_backup={})
    (data / "einstellungen.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")
    (data / PENDING).unlink(missing_ok=True)
    return kept


def finish_restore(source):
    """Delete the unpacked import after its archive files were restored."""
    source = Path(source)
    if (source / MARKER).exists():
        shutil.rmtree(source, ignore_errors=True)
