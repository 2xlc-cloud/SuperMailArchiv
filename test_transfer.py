import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import archive
import maintenance
import transfer
from archive_set import ArchiveSet
from protection import seal, unseal


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.data = root / "data"
        self.data.mkdir()
        self.archive = ArchiveSet(self.data / "Konten")
        self.key = self.archive.save_account(archive.Account("example.org", 993, "Anna"))
        self.archive.remember_password(self.key, archive.Account("example.org", 993, "Anna"), "Geheim-Mail-1")
        (self.data / "einstellungen.json").write_text(json.dumps({"theme": "slate", "database": "D:\\alt"}))
        (self.data / "webansicht.json").write_text('{"theme": "Petrol"}')
        (self.data / "webzugriff.dat").write_bytes(seal(b'{"password": "Web-Geheim"}'))
        self.export = root / "export.zip"

    def make_export(self):
        return transfer.export_all(self.data, self.archive.files(), self.export, "Export-Passwort", program=self.data / "einstellungen.json")

    def test_export_contains_no_readable_secret(self):
        self.make_export()
        with zipfile.ZipFile(self.export) as zf:
            names = zf.namelist()
            self.assertIn("manifest.json", names)
            self.assertIn("Archiv/Konto-1.sqlite3", names)
            self.assertIn("Einstellungen/webzugriff.dat.x", names)
            for name in names:
                blob = zf.read(name)
                self.assertNotIn(b"Geheim-Mail-1", blob)
                self.assertNotIn(b"Web-Geheim", blob)

    def test_import_restores_secrets_for_this_user(self):
        self.make_export()
        other = Path(self.folder.name) / "neu"
        other.mkdir()
        manifest = transfer.read_manifest(self.export)
        with self.assertRaises(transfer.WrongPassword):
            transfer.open_vault(manifest, "falsch")
        vault = transfer.open_vault(manifest, "Export-Passwort")
        staging, count = transfer.stage_import(self.export, other, vault)
        self.assertEqual(count, 1)
        copy = ArchiveSet(staging)
        self.assertEqual(copy.account_password(next(iter(copy.saved_accounts()))), "Geheim-Mail-1")
        self.assertEqual(unseal((staging / "Einstellungen" / "webzugriff.dat").read_bytes()), b'{"password": "Web-Geheim"}')

    def test_pending_settings_are_applied_once(self):
        self.make_export()
        other = Path(self.folder.name) / "neu"
        other.mkdir()
        (other / "einstellungen.json").write_text(json.dumps({"theme": "dark", "database": "E:\\hier"}))
        vault = transfer.open_vault(transfer.read_manifest(self.export), "Export-Passwort")
        staging, _ = transfer.stage_import(self.export, other, vault)
        transfer.schedule(other, staging)
        kept = transfer.apply_pending(other)
        settings = json.loads((other / "einstellungen.json").read_text())
        self.assertEqual((settings["theme"], settings["database"], settings["restore_from"]),
                         ("slate", "E:\\hier", str(staging)))
        self.assertEqual(json.loads((kept / "einstellungen.json").read_text())["theme"], "dark")
        self.assertEqual(unseal((other / "webzugriff.dat").read_bytes()), b'{"password": "Web-Geheim"}')
        self.assertIsNone(transfer.apply_pending(other))
        maintenance.restore_archive(other / "Konten", staging)
        restored = ArchiveSet(other / "Konten")
        self.assertEqual(restored.account_password(next(iter(restored.saved_accounts()))), "Geheim-Mail-1")
        transfer.finish_restore(staging)
        self.assertFalse(staging.exists())

    def test_vault_detects_tampering(self):
        vault = transfer.Vault("passwort-123")
        blob = bytearray(vault.lock(b"hallo"))
        self.assertEqual(vault.unlock(bytes(blob)), b"hallo")
        blob[21] ^= 1
        with self.assertRaises(transfer.WrongPassword):
            vault.unlock(bytes(blob))


if __name__ == "__main__":
    unittest.main()
