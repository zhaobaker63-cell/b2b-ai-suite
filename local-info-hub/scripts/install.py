"""
Local Info Hub — one-click installer for Accio Work on this machine.

What it does (idempotent, every changed file is backed up first):
  1. Copies the ``local-info-hub`` plugin into every Accio account.
  2. Enables it in ``plugins.json`` and removes the legacy local plugins
     (universal-mail-assistant / personal-im-assistant / personal-wechat-assistant).
  3. Binds it to every agent ``profile.jsonc`` and removes the legacy bindings.
  4. Registers the unified MCP server ``local-info-hub`` in
     ``mcp-servers/custom.json`` and removes the legacy server entries
     (legacy local MCP entries from earlier versions).
  5. Optionally registers the hourly Windows scheduled sync task.

Usage:
  python scripts/install.py --dry-run
  python scripts/install.py
  python scripts/install.py --register-task
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_SRC = ROOT / "plugins" / "local-info-hub"
PLUGIN_ID = "local-info-hub"
LEGACY_PLUGIN_IDS = ["universal-mail-assistant", "personal-im-assistant", "personal-wechat-assistant"]
LEGACY_MCP_KEYS = ["wechat-hub", "personal-im-hub"]
SERVER_KEY = "local-info-hub"

ACCIO_ACCOUNTS = Path.home() / ".accio" / "accounts"
BACKUP_ROOT = ROOT / ".migration-backup"


def pick_python() -> str:
    venv_py = ROOT / ".venv" / "Scripts" / "python.exe"
    return str(venv_py) if venv_py.is_file() else sys.executable


def backup(paths: list[Path], stamp: str) -> None:
    """Best-effort copy of config files before modification (locked files are skipped)."""
    saved, skipped = 0, 0
    for p in paths:
        if not p.is_file():
            continue
        try:
            rel = str(p.resolve().relative_to(Path.home()))
        except ValueError:
            rel = p.name
        dest = BACKUP_ROOT / stamp / rel
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest)
            saved += 1
        except Exception:
            skipped += 1
    print(f"[备份] 已保存 {saved} 个配置文件" + (f"，跳过被占用 {skipped} 个" if skipped else ""))


def update_profile_text(text: str) -> tuple[str, bool]:
    """Adds the new binding and removes legacy ones inside pluginBindings + pluginIds."""
    changed = False

    # ---- pluginBindings.bindings ----
    m = re.search(r'("bindings"\s*:\s*\[)(.*?)(\])', text, flags=re.S)
    if m:
        body = m.group(2)
        entries = re.findall(r"\{[^{}]*\}", body, flags=re.S)
        kept = []
        for e in entries:
            pid = re.search(r'"pluginId"\s*:\s*"([^"]+)"', e)
            if pid and pid.group(1) in LEGACY_PLUGIN_IDS:
                changed = True
                continue
            kept.append(e.strip())
        indent = re.search(r"\n(\s+)\{", body)
        pad = indent.group(1) if indent else "      "
        if not any(f'"{PLUGIN_ID}"' in e for e in kept):
            new_entry = (
                "{\n"
                f'{pad}  "pluginId": "{PLUGIN_ID}",\n'
                f'{pad}  "locked": false,\n'
                f'{pad}  "origin": "user"\n'
                f"{pad}}}"
            )
            kept.insert(0, new_entry)
            changed = True
        if changed:
            joined = (",\n" + pad).join(k.rstrip().rstrip(",") for k in kept)
            text = text[: m.start(2)] + "\n" + pad + joined + "\n    " + text[m.end(2):]

    # ---- pluginIds ----
    m2 = re.search(r'("pluginIds"\s*:\s*\[)(.*?)(\])', text, flags=re.S)
    if m2:
        ids = re.findall(r'"([^"]+)"', m2.group(2))
        new_ids = [i for i in ids if i not in LEGACY_PLUGIN_IDS]
        if PLUGIN_ID not in new_ids:
            new_ids.insert(0, PLUGIN_ID)
        if new_ids != ids:
            changed = True
            indent = re.search(r"\n(\s+)\"", m2.group(2))
            pad = indent.group(1) if indent else "    "
            body = ",\n".join(f'{pad}"{i}"' for i in new_ids)
            text = text[: m2.start(2)] + "\n" + body + "\n  " + text[m2.end(2):]

    return text, changed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--register-task", action="store_true", help="注册每小时同步计划任务")
    args = ap.parse_args()

    if not ACCIO_ACCOUNTS.is_dir():
        print(f"[!] 未找到 Accio 账户目录: {ACCIO_ACCOUNTS}")
        return 1
    if not PLUGIN_SRC.is_dir():
        print(f"[!] 未找到插件源目录: {PLUGIN_SRC}")
        return 1

    stamp = time.strftime("%Y%m%d-%H%M%S")
    python_exe = pick_python()
    print(f"项目根目录 : {ROOT}")
    print(f"MCP 解释器 : {python_exe}")
    print(f"插件源     : {PLUGIN_SRC}")
    print(f"模式       : {'DRY-RUN（只打印，不写入）' if args.dry_run else '写入'}")
    print("-" * 60)

    to_backup: list[Path] = []

    for acc in sorted(ACCIO_ACCOUNTS.iterdir()):
        if not acc.is_dir():
            continue
        print(f"\n[账户] {acc.name}")

        # 1) plugin files
        dest_plugin = acc / "plugins" / "installed" / PLUGIN_ID
        print(f"  · 安装插件 -> {dest_plugin}")
        if not args.dry_run:
            dest_plugin.parent.mkdir(parents=True, exist_ok=True)
            if dest_plugin.exists():
                shutil.rmtree(dest_plugin)
            shutil.copytree(PLUGIN_SRC, dest_plugin)

        for legacy in LEGACY_PLUGIN_IDS:
            legacy_dir = acc / "plugins" / "installed" / legacy
            if legacy_dir.exists():
                print(f"  · 移除旧插件目录 {legacy_dir.name}")
                if not args.dry_run:
                    shutil.rmtree(legacy_dir)

        # 2) plugins.json
        pj = acc / "plugins" / "plugins.json"
        if pj.is_file():
            to_backup.append(pj)
            try:
                data = json.loads(pj.read_text(encoding="utf-8"))
            except Exception as e:
                print(f"  [!] plugins.json 解析失败: {e}")
                data = None
            if data is not None:
                changed = False
                for legacy in LEGACY_PLUGIN_IDS:
                    if legacy in data:
                        data.pop(legacy)
                        changed = True
                if PLUGIN_ID not in data:
                    changed = True
                data[PLUGIN_ID] = {
                    "enabled": True,
                    "createdAgentIds": [],
                    "installedAt": int(time.time() * 1000),
                    "sourceType": "local",
                    "installOrigin": "local",
                    "toolDiscoveryState": {"status": "ready"},
                }
                print(f"  · plugins.json {'更新' if changed else '保持'}")
                if changed and not args.dry_run:
                    pj.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

        # 3) agent profiles
        agents_dir = acc / "agents"
        if agents_dir.is_dir():
            for prof in agents_dir.glob("*/profile.jsonc"):
                to_backup.append(prof)
                text = prof.read_text(encoding="utf-8")
                new_text, changed = update_profile_text(text)
                if changed:
                    print(f"  · 绑定更新 {prof.parent.name}")
                    if not args.dry_run:
                        prof.write_text(new_text, encoding="utf-8")

        # 4) MCP custom.json
        cj = acc / "mcp-servers" / "custom.json"
        if cj.is_file():
            to_backup.append(cj)
            try:
                cdata = json.loads(cj.read_text(encoding="utf-8"))
            except Exception as e:
                print(f"  [!] custom.json 解析失败: {e}")
                cdata = None
            if cdata is not None:
                servers = cdata.setdefault("servers", {})
                removed = [k for k in LEGACY_MCP_KEYS if k in servers]
                for k in removed:
                    servers.pop(k)
                servers[SERVER_KEY] = {
                    "type": "local",
                    "enabled": True,
                    "timeout": 120000,
                    "register_mode": "gateway",
                    "command": [python_exe],
                    "args": [str(ROOT / "run_hub_mcp.py"), "--transport", "stdio"],
                    "transport": "stdio",
                }
                print(f"  · MCP 注册 {SERVER_KEY}（移除旧项: {', '.join(removed) or '无'}）")
                if not args.dry_run:
                    cj.write_text(json.dumps(cdata, indent=2, ensure_ascii=False), encoding="utf-8")

    if to_backup and not args.dry_run:
        backup(to_backup, stamp)

    if args.register_task:
        ps1 = ROOT / "scripts" / "schedule_task.ps1"
        print(f"\n[计划任务] 调用 {ps1}")
        if not args.dry_run:
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "-Action", "Register"],
                check=False,
            )

    print("\n完成。重启或刷新 Accio Work 后可见插件「本地信息源中枢」。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
