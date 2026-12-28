"""Build the standalone Windows program and per-user MSI from this checkout."""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from uuid import UUID, uuid4, uuid5
from xml.etree import ElementTree as ET

from prepare_toolchain import ROOT, TOOLCHAIN


WIX_NS = "http://wixtoolset.org/schemas/v4/wxs"
UI_NS = WIX_NS + "/ui"
PRODUCT = "CRM Data Assistant"
APP_FOLDER = "CRMDataAssistant"
EXECUTABLE = "CRMUpdate.exe"
UPGRADE_CODE = "AF255389-517E-4C91-9C23-82F1642315BF"
APP_ARCHIVE = "CRMDataAssistant-Portable.zip"
INSTALLER = "CRMDataAssistant-Setup.msi"
EXCLUDES = ("localdb", "crm_service", "sync", "manual_update", "update_validation",
            "bridge", "data_mapping", "projections")


def check_payload_file(relative):
    """Refuse local state and data before either MSI or portable publication."""
    relative = Path(relative)
    parts = [part.casefold() for part in relative.parts]
    name = parts[-1]
    if relative.as_posix().casefold() == "_internal/certifi/cacert.pem":
        return  # Public certificate authorities supplied by certifi.
    if (set(parts[:-1]) & {"private", "backups", "logs", "reports", ".git", ".codex"}
            or name in {".env", "settings.json", "config.local.json", "crm-profile.zip"}
            or name.startswith(".env.")
            or relative.suffix.casefold() in {".bak", ".mdf", ".ldf", ".key", ".pem", ".pfx",
                                             ".db", ".sqlite", ".sqlite3", ".sql", ".csv", ".xlsx"}):
        raise ValueError("Private or database file found in program payload")


def make_payload(stage):
    build_env = dict(os.environ, PYINSTALLER_CONFIG_DIR=str(stage / "pyinstaller-cache"), PYTHONUTF8="1")
    native_tcl = subprocess.run([sys.executable, "-c", "import tkinter as t; t.Tcl()"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if native_tcl.returncode:
        tcl = TOOLCHAIN / "tcltk-8.6.12/tcl"
        build_env.update(TCL_LIBRARY=str(tcl / "tcl8.6"), TK_LIBRARY=str(tcl / "tk8.6"))
    build_env["PYTHONPATH"] = str(TOOLCHAIN / "pyinstaller")
    command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir", "--console",
               "--noupx", "--name", Path(EXECUTABLE).stem, "--distpath", str(stage),
               "--workpath", str(stage / "build"), "--specpath", str(stage),
               "--copy-metadata", "mcp", "--collect-submodules", "anyio._backends",
               "--hidden-import", "win32timezone", "--hidden-import", "win32com.client",
               "--paths", str(ROOT)]
    for name in EXCLUDES:
        command.extend(("--exclude-module", name))
    subprocess.run([*command, str(ROOT / "crm_app.py")], cwd=ROOT, env=build_env, check=True)
    payload = stage / Path(EXECUTABLE).stem
    if not (payload / "_internal/_tcl_data/init.tcl").is_file() or not (payload / "_internal/_tk_data/tk.tcl").is_file():
        raise RuntimeError("PyInstaller omitted Tcl or Tk library data")
    return payload


def build_installer_xml(payload, path, version):
    ET.register_namespace("", WIX_NS)
    ET.register_namespace("ui", UI_NS)
    tree = ET.Element(f"{{{WIX_NS}}}Wix")

    def node(parent, tag, namespace=WIX_NS, **attributes):
        return ET.SubElement(parent, f"{{{namespace}}}{tag}", attributes)

    package = node(tree, "Package", Name=PRODUCT, Version=version, Manufacturer="CRM AI Bridge",
                   UpgradeCode=UPGRADE_CODE, Scope="perUser", InstallerVersion="500")
    node(package, "MediaTemplate", EmbedCab="yes", CompressionLevel="high")
    node(package, "MajorUpgrade", DowngradeErrorMessage="A newer version is already installed.",
         Schedule="afterInstallInitialize")
    install_registry = r"Software\CRM AI Bridge\CRM Data Assistant"
    previous = node(package, "Property", Id="PREVIOUSINSTALLDIR")
    node(previous, "RegistrySearch", Id="PreviousInstallPath", Root="HKCU", Key=install_registry,
         Name="InstallPath", Type="raw")
    node(package, "SetProperty", Id="INSTALLFOLDER", Value="[PREVIOUSINSTALLDIR]", After="AppSearch",
         Sequence="both", Condition="PREVIOUSINSTALLDIR AND (Installed OR WIX_UPGRADE_DETECTED)")
    node(package, "WixUI", UI_NS, Id="WixUI_InstallDir", InstallDirectory="INSTALLFOLDER")
    local = node(package, "StandardDirectory", Id="LocalAppDataFolder")
    programs = node(local, "Directory", Id="UserPrograms", Name="Programs")
    app = node(programs, "Directory", Id="INSTALLFOLDER", Name=APP_FOLDER)
    feature = node(package, "Feature", Id="Application", Title=PRODUCT, Level="1")
    registry = r"Software\CRM AI Bridge\CRM Data Assistant\InstalledComponents"

    def component(parent, identity, cleanup=False):
        identifier = "C_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        part = node(parent, "Component", Id=identifier, Guid=str(uuid5(UUID(UPGRADE_CODE), identity)))
        node(part, "RegistryValue", Root="HKCU", Key=registry, Name=identifier,
             Type="integer", Value="1", KeyPath="yes")
        if cleanup:
            node(part, "RemoveFolder", Id="R_" + identifier, On="uninstall")
        node(feature, "ComponentRef", Id=identifier)
        return part

    def include(folder, directory):
        relative = folder.relative_to(payload).as_posix()
        files = sorted(p for p in folder.iterdir() if p.is_file())
        if files:
            part = component(directory, "files:" + relative, cleanup=True)
            for file in files:
                check_payload_file(file.relative_to(payload))
                identity = hashlib.sha256(file.relative_to(payload).as_posix().encode("utf-8")).hexdigest()[:24]
                node(part, "File", Id="F_" + identity, Source=str(file))
        for sub in sorted(p for p in folder.iterdir() if p.is_dir()):
            identity = hashlib.sha256(sub.relative_to(payload).as_posix().encode("utf-8")).hexdigest()[:24]
            include(sub, node(directory, "Directory", Id="D_" + identity, Name=sub.name))

    include(payload, app)
    install_path = component(app, "install-path")
    node(install_path, "RegistryValue", Root="HKCU", Key=install_registry, Name="InstallPath",
         Type="string", Value="[INSTALLFOLDER]")
    for folder_id in ("DesktopFolder", "ProgramMenuFolder"):
        shortcut_directory = node(package, "StandardDirectory", Id=folder_id)
        part = component(shortcut_directory, "shortcut:" + folder_id)
        node(part, "Shortcut", Id="S_" + folder_id, Name=PRODUCT, Description=PRODUCT,
             Target="[INSTALLFOLDER]" + EXECUTABLE, WorkingDirectory="INSTALLFOLDER")

    ET.indent(tree, space="  ")
    ET.ElementTree(tree).write(path, encoding="utf-8", xml_declaration=True)


def build_installer(payload, stage, version):
    wxs = stage / "CRMDataAssistant.wxs"
    build_installer_xml(payload, wxs, version)
    wix = TOOLCHAIN / "wix/tools/net6.0/any/wix.dll"
    wix_ui = TOOLCHAIN / "wixui/wixext5/WixToolset.UI.wixext.dll"
    dest = stage / INSTALLER
    subprocess.run(["dotnet", str(wix), "build", "-nologo", "-arch", "x64", "-culture", "zh-CN",
                    "-ext", str(wix_ui), "-intermediateFolder", str(stage / "wix-temp"),
                    "-pdbtype", "none", "-o", str(dest), str(wxs)], check=True)
    return dest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default="1.0.0")
    parser.add_argument("--output", type=Path, default=ROOT / "dist/crm")
    parser.add_argument("--stage-only", action="store_true", help="Build for local QA without promoting artifacts")
    parser.add_argument("--payload", type=Path, help="Repackage a previously built program from the build directory")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", args.version):
        raise ValueError("Expected major.minor.patch version")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    stage = output / ("build-" + uuid4().hex)
    stage.mkdir()
    if args.payload:
        source = args.payload.resolve(strict=True)
        if not source.is_relative_to(output) or not (source / EXECUTABLE).is_file():
            raise ValueError("Previously built program must be in the build directory")
        payload = stage / Path(EXECUTABLE).stem
        shutil.copytree(source, payload)
    else:
        payload = make_payload(stage)
    installer = build_installer(payload, stage, args.version)
    with zipfile.ZipFile(stage / APP_ARCHIVE, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(payload.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(stage).as_posix())
    if args.stage_only:
        output = stage
    else:
        items = (payload, installer, stage / APP_ARCHIVE)
        for item in items:
            if (output / item.name).exists():
                raise FileExistsError(f"Preserving the existing artifact at {output / item.name}")
        for item in items:
            shutil.move(str(item), str(output / item.name))
    sums = []
    for name in (INSTALLER, APP_ARCHIVE, f"{Path(EXECUTABLE).stem}/{EXECUTABLE}"):
        with (output / name).open("rb") as stream:
            sums.append(f"{hashlib.file_digest(stream, 'sha256').hexdigest()}  {name}")
    (output / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="ascii")
    print(f"Windows artifacts ready in {output}")


if __name__ == "__main__":
    main()
