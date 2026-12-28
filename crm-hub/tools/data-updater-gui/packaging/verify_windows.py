"""Test a built release, including optional isolated MSI install and removal."""
import argparse
import asyncio
import json
import os
import subprocess
import tempfile
import winreg
import zipfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def existing_installation():
    key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as parent:
                    for index in range(winreg.QueryInfoKey(parent)[0]):
                        try:
                            with winreg.OpenKey(parent, winreg.EnumKey(parent, index)) as item:
                                if winreg.QueryValueEx(item, "DisplayName")[0] == "CRM Data Assistant":
                                    return True
                        except FileNotFoundError:
                            continue
            except FileNotFoundError:
                continue
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--evidence-dir", required=True, type=Path)
    parser.add_argument("--install-test", action="store_true")
    args = parser.parse_args()
    dist, home, evidence = (getattr(args, key).resolve() for key in ("dist", "state_dir", "evidence_dir"))
    evidence.mkdir(parents=True)
    config_before = (home / "settings.json").read_bytes()
    env = {k: v for k, v in os.environ.items() if k.upper() not in {"PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "TCL_LIBRARY", "TK_LIBRARY"}}
    result = {}

    def command(exe, flag):
        process = subprocess.run([str(exe), "--state-dir", str(home), flag], cwd=exe.parent,
                                 env=env, text=True, encoding="utf-8", capture_output=True, timeout=90)
        if process.returncode:
            raise RuntimeError(process.stderr[-1600:] + " " + process.stdout[-350:])
        return json.loads(process.stdout)

    async def test_mcp(exe):
        params = StdioServerParameters(command=str(exe), args=["--state-dir", str(home), "--mcp"], cwd=str(exe.parent), env=env)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools

            async def call(name, values):
                response = await session.call_tool(name, values)
                if response.isError:
                    raise ValueError(f"MCP {name} failed")
                return response.structuredContent

            state = await call("get_database_status", {})
            assert state["access_mode"] == "READ_ONLY" and not state["is_sysadmin"]
            ranks = await call("get_quarterly_top_customers", {"year": 2026, "quarter": 3, "task_id": state["task_id"]})
            assert ranks["snapshot_id"] == state["snapshot_id"]
            factory = await call("get_customer_factory_distribution", {"customer_id": ranks["rankings"]["USD"][0]["customer_id"], "task_id": state["task_id"]})
            assert factory["factories"]
            return {"tools": len(tools), "reader_read_only": True, "ranks": {k: len(v) for k, v in ranks["rankings"].items()}, "factory": "PASS"}

    installed = False
    package = dist / "CRMDataAssistant-Setup.msi"
    try:
        result["original"] = command(dist / "CRMUpdate/CRMUpdate.exe", "--self-test")
        relocation = evidence / "其他目录 Portable"
        relocation.mkdir()
        with zipfile.ZipFile(dist / "CRMDataAssistant-Portable.zip") as archive:
            archive.extractall(relocation)
        portable = relocation / "CRMUpdate/CRMUpdate.exe"
        result["alternate_directory"] = command(portable, "--self-test")
        assert result["original"]["frozen"] and result["alternate_directory"]["frozen"]
        result["portable_mcp"] = asyncio.run(asyncio.wait_for(test_mcp(portable), 70))
        if args.install_test:
            if existing_installation():
                raise RuntimeError("Existing installation preserved")
            install = Path(tempfile.mkdtemp(prefix="CRM MSI Test ")) / "Installed App"
            command_line = subprocess.list2cmdline(["msiexec.exe", "/i", str(package), "/qn", "/norestart", "/l*v", str(evidence / "install.log")])
            command_line += f' INSTALLFOLDER="{install}"'
            process = subprocess.run(command_line, timeout=120)
            result["msi_exit"] = process.returncode
            if process.returncode:
                raise RuntimeError(f"MSI install returned {process.returncode}")
            installed = True
            executable = install / "CRMUpdate.exe"
            result["msi_app"] = command(executable, "--self-test")
            result["msi_mcp"] = asyncio.run(asyncio.wait_for(test_mcp(executable), 70))
            result["msi_preflight"] = command(executable, "--check")["ok"]
            import win32com.client
            shell = win32com.client.Dispatch("WScript.Shell")
            shortcut = Path(shell.SpecialFolders("Desktop")) / "CRM Data Assistant.lnk"
            result["shortcut"] = shortcut.is_file() and Path(shell.CreateShortCut(str(shortcut)).TargetPath) == executable
            assert result["shortcut"]
    finally:
        if installed:
            process = subprocess.run(["msiexec.exe", "/x", str(package), "/qn", "/norestart", "/l*v", str(evidence / "uninstall.log")], timeout=120)
            result["uninstall"] = {"exit": process.returncode, "program_removed": not executable.exists(),
                                   "settings_preserved": (home / "settings.json").read_bytes() == config_before,
                                   "reports_preserved": bool(list((home / "reports").glob("update-*.json")))}
        (evidence / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
        print(f"Evidence: {evidence / 'result.json'}")


if __name__ == "__main__":
    main()
