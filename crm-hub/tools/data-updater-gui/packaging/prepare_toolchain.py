"""Fetch pinned Windows build tools into the build tree, never install them system-wide."""

import ctypes
import hashlib
import msilib
import os
import shutil
import ssl
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

from pip._vendor import certifi


ROOT = Path(__file__).resolve().parents[1]
TOOLCHAIN = Path(os.getenv("CRM_BUILD_TOOLS", ROOT / "dist/crm/toolchain")).resolve()
PACKAGES = {
    # The minimal build interpreter's bundled DLL uses Tcl/Tk 8.6.12.
    # Extract only its matching script library, not the Python 3.11 extension.
    "tcltk-8.6.12.msi": (
        "https://www.python.org/ftp/python/3.11.9/amd64/tcltk.msi",
        "c8845743fb77abec0f01faa823bf3300e2113ef344758fc36360fee3dd71a8a8",
    ),
    "wix.nupkg": (
        "https://api.nuget.org/v3-flatcontainer/wix/5.0.2/wix.5.0.2.nupkg",
        "f30ef0c74e2a986126539c5780be93ac24e8136eaf723b1937b26272703ae173",
    ),
    "wixui.nupkg": (
        "https://api.nuget.org/v3-flatcontainer/wixtoolset.ui.wixext/5.0.2/wixtoolset.ui.wixext.5.0.2.nupkg",
        "5ef2c707614b9f70b6bbadd2d4abcb4124efee215e9b16bfbc80113079a604c7",
    ),
}


def fetch(name):
    uri, expected = PACKAGES[name]
    target = TOOLCHAIN / name
    if not target.exists():
        context = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(uri, context=context, timeout=60) as response:
            payload = response.read(24 * 1024 * 1024)
        if hashlib.sha256(payload).hexdigest() != expected:
            raise ValueError(f"Downloaded {name} did not match its pinned SHA-256")
        target.write_bytes(payload)
    with target.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError(f"Cached {name} did not match its pinned SHA-256")
    return target


def read_cabinet(package, destination):
    """Extract the MSI's signed embedded cabinet without running its installer."""
    msi = ctypes.windll.msi
    database = ctypes.c_uint()
    view = ctypes.c_uint()
    record = ctypes.c_uint()

    def check(result):
        if result:
            raise OSError(f"MSI cabinet extraction failed with code {result}")

    try:
        check(msi.MsiOpenDatabaseW(str(package), None, ctypes.byref(database)))
        check(msi.MsiDatabaseOpenViewW(database,
            "SELECT `Data` FROM `_Streams` WHERE `Name` = 'cab1.cab'", ctypes.byref(view)))
        check(msi.MsiViewExecute(view, 0))
        check(msi.MsiViewFetch(view, ctypes.byref(record)))
        buffer = ctypes.create_string_buffer(65536)
        with destination.open("wb") as stream:
            while True:
                count = ctypes.c_uint(len(buffer))
                check(msi.MsiRecordReadStream(record, 1, buffer, ctypes.byref(count)))
                if not count.value:
                    return
                stream.write(buffer.raw[:count.value])
    finally:
        for handle in (record, view, database):
            if handle.value:
                msi.MsiCloseHandle(handle)


def select_rows(database, query, columns):
    view = database.OpenView(query)
    view.Execute(None)
    try:
        while record := view.Fetch():
            yield tuple(record.GetString(i) for i in range(1, columns + 1))
    finally:
        view.Close()


def extract_tcl():
    package = fetch("tcltk-8.6.12.msi")
    destination = TOOLCHAIN / "tcltk-8.6.12"
    if (destination / "tcl/tcl8.6/init.tcl").exists() and (destination / "tcl/tk8.6/tk.tcl").exists():
        return
    cabinet = TOOLCHAIN / "tcltk-8.6.12.cab"
    read_cabinet(package, cabinet)
    expanded = TOOLCHAIN / "cab-8.6.12"
    expanded.mkdir(exist_ok=True)
    if not (expanded / "tcl_tcl8.6_init.tcl").exists():
        subprocess.run(["expand.exe", "-F:*", str(cabinet), str(expanded)], check=True,
                       stdout=subprocess.DEVNULL)
    db = msilib.OpenDatabase(str(package), 0)
    directories = {name: (parent, path) for name, parent, path in
                   select_rows(db, "SELECT `Directory`, `Directory_Parent`, `DefaultDir` FROM `Directory`", 3)}
    components = dict(select_rows(db, "SELECT `Component`, `Directory_` FROM `Component`", 2))

    def relative_directory(directory):
        if directory == "InstallDirectory":
            return Path()
        parent, name = directories[directory]
        if not parent:
            raise ValueError(f"Unexpected Tcl/Tk MSI directory {directory}")
        return relative_directory(parent) / name.split(":", 1)[0].split("|")[-1]

    for file_id, component, filename in select_rows(
        db, "SELECT `File`, `Component_`, `FileName` FROM `File`", 3,
    ):
        directory = components[component]
        if not directory.startswith(("tcl_tcl8.6", "tcl_tk8.6")):
            continue
        target = destination / relative_directory(directory) / filename.split("|")[-1]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(expanded / file_id, target)


def main():
    TOOLCHAIN.mkdir(parents=True, exist_ok=True)
    native_tcl = subprocess.run([sys.executable, "-c", "import tkinter as t; t.Tcl()"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if native_tcl.returncode:
        extract_tcl()
    for module in ("wix", "wixui"):
        with zipfile.ZipFile(fetch(f"{module}.nupkg")) as archive:
            archive.extractall(TOOLCHAIN / module)
    if not (TOOLCHAIN / "pyinstaller/PyInstaller/__init__.py").exists():
        subprocess.run([sys.executable, "-m", "pip", "--disable-pip-version-check", "install",
                        "--no-cache-dir", "--target", str(TOOLCHAIN / "pyinstaller"),
                        "pyinstaller==6.22.3", "pyinstaller-hooks-contrib==2026.9"], check=True)
    print(f"Build tools ready in {TOOLCHAIN}")


if __name__ == "__main__":
    main()
