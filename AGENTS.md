# SuperNMail

Nach jeder abgeschlossenen Änderung die Tests ausführen und mit `python build_exe.py` eine aktuelle Windows-EXE erstellen. Den integrierten Web-Selbsttest und die Prüfsummen prüfen. Anschließend die zugehörigen Änderungen committen und auf den konfigurierten Remote-Branch pushen. Build-Dateien bleiben in `dist/`. Danach immer ein GitHub-Release mit dem Tag `v<Version>` und den fünf Dateien aus `dist/` erstellen (siehe README, Versionierung und EXE-Build).
