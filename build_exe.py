"""Build a standalone Windows executable with the version from app_info.py."""

import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from app_info import APP_NAME, VERSION, VERSION_TEXT
from program_icon import ico_icon


def version_resource():
    windows_version = (*VERSION, 0)
    return f"""VSVersionInfo(
    ffi=FixedFileInfo(
        filevers={windows_version!r}, prodvers={windows_version!r},
        mask=0x3f, flags=0, OS=0x40004, fileType=0x1, subtype=0, date=(0, 0)
    ),
    kids=[
        StringFileInfo([StringTable('040704B0', [
            StringStruct('FileDescription', {APP_NAME!r}),
            StringStruct('FileVersion', {VERSION_TEXT!r}),
            StringStruct('InternalName', {APP_NAME!r}),
            StringStruct('OriginalFilename', {APP_NAME + '.exe'!r}),
            StringStruct('ProductName', {APP_NAME!r}),
            StringStruct('ProductVersion', {VERSION_TEXT!r}),
        ])]),
        VarFileInfo([VarStruct('Translation', [1031, 1200])])
    ]
)
"""


def main():
    if sys.platform != "win32":
        raise SystemExit("Die Windows-EXE muss unter Windows gebaut werden.")
    try:
        from PyInstaller.__main__ import run
    except ModuleNotFoundError as error:
        if error.name != "PyInstaller":
            raise
        raise SystemExit("Bitte PyInstaller installieren: python -m pip install pyinstaller") from None

    project = Path(__file__).resolve().parent
    build = project / "build"
    build.mkdir(exist_ok=True)
    resource = build / "version_info.txt"
    resource.write_text(version_resource(), encoding="utf-8")
    icon = build / f"{APP_NAME}.ico"
    icon.write_bytes(ico_icon())
    # Bundle the web client as a module, independent of the source directory.
    assets = {name: (project / "web" / name).read_bytes() for name in ("index.html", "app.js", "style.css")}
    (build / "_bundled_web.py").write_text(f"FILES = {assets!r}\n", encoding="utf-8")
    run([
        "--noconfirm", "--clean", "--onefile", "--windowed", "--noupx",
        # Extract modules at startup. Otherwise late imports reopen the EXE by
        # name using stale PYZ offsets after an in-place update or rollback.
        "--debug=noarchive",
        "--name", APP_NAME, "--version-file", str(resource), "--icon", str(icon),
        "--workpath", str(build / "work"), "--specpath", str(build),
        "--distpath", str(project / "dist"),
        "--paths", str(build), "--hidden-import", "_bundled_web",
        # HTML view (1.19.0): tkinterweb loads the Tkhtml library and its resource files at run time.
        "--collect-all", "tkinterweb", "--collect-all", "tkinterweb_tkhtml",
        # Pillow uses numpy only if installed; the program does not need it (about 18 MB less, 1.23.0).
        "--exclude-module", "numpy",
        str(project / "app.py"),
    ])
    exe = project / "dist" / f"{APP_NAME}.exe"
    subprocess.run([exe, "--test-web"], check=True, timeout=60)
    check_update_imports(exe)
    write_release_files(project / "dist")


def check_update_imports(exe):
    """Replace only a disposable copy while its process is waiting to import modules."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / exe.name
        shutil.copyfile(exe, copy)
        with subprocess.Popen([copy, "--test-update-imports"], cwd=folder) as child:
            deadline = time.monotonic() + 45
            while not (Path(folder) / "ready").exists():
                if child.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("Update-Selbsttest konnte nicht starten.")
                time.sleep(0.05)
            copy.rename(copy.with_suffix(".exe.old"))
            # No valid module data at the old offsets, as in a different build.
            copy.write_bytes(b"Replacement")
            (Path(folder) / "replaced").touch()
            if child.wait(timeout=45):
                raise RuntimeError("Modulimport nach EXE-Austausch fehlgeschlagen.")
    print("Update-Selbsttest erfolgreich")


def write_release_files(dist):
    """SHA256SUMS.txt (and its signature, if the signing key exists) for a GitHub release; see README."""
    import hashlib

    from app_info import LEGACY_NAMES

    exe = dist / f"{APP_NAME}.exe"
    # Same program under the earlier names, so installed older versions find their update (see README).
    copies = [dist / f"{name}.exe" for name in LEGACY_NAMES]
    for copy in copies:
        shutil.copyfile(exe, copy)
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    sums = dist / "SHA256SUMS.txt"
    sums.write_text("".join(f"{digest} *{path.name}\n" for path in (exe, *copies)), encoding="utf-8")
    sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
    import sign_release

    if sign_release.key_path().exists():
        print(f"Signiert: {sign_release.sign_file(sums)}")
    else:
        print(f"Kein Signaturschlüssel ({sign_release.key_path()}): {sums.name} ist nicht signiert; "
              "Updates akzeptieren diese Release nicht.")


if __name__ == "__main__":
    main()
