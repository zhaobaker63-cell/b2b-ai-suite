"""
TIM / QQ Msg3.0.db Decryption Key Capturer.
Uses lightweight Frida hook on KernelUtil.dll!sqlite3_key (offset 0x8887a).
Automatically captures the 16-byte TEA key when TIM logs in, and saves via DPAPI.
"""
from __future__ import annotations

import sys
import os
import json
import time
from pathlib import Path

# Allow direct execution: python channels/qq_tim/key_capture.py
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from hub.dpapi import DPAPICache

try:
    import frida
    import psutil
except ImportError as e:
    print(f"Missing dependency: {e}. Please run: pip install frida psutil")
    sys.exit(1)

HOOK_SCRIPT = """
const kernel_util = Process.getModuleByName('KernelUtil.dll');
if (kernel_util) {
    // sqlite3_key signature: 55 8b ec 56 6b 75 10 11 83 7d 10 10 74 0d 68 17 02 00 00 e8
    const pattern = "55 8b ec 56 6b 75 10 11 83 7d 10 10 74 0d 68 17 02 00 00 e8";
    const matches = Memory.scanSync(kernel_util.base, kernel_util.size, pattern);
    
    if (matches.length > 0) {
        const keyFuncAddr = matches[0].address;
        send({type: "info", text: "Located sqlite3_key in KernelUtil.dll at " + keyFuncAddr});
        
        Interceptor.attach(keyFuncAddr, {
            onEnter: function (args) {
                const dbHandle = args[0];
                const keyPtr = args[1];
                const keyLen = args[2].toInt32();
                
                if (keyLen === 16) {
                    const keyBytes = keyPtr.readByteArray(16);
                    const hexArr = [];
                    const u8 = new Uint8Array(keyBytes);
                    for (let i = 0; i < u8.length; i++) {
                        hexArr.push(('0' + u8[i].toString(16)).slice(-2));
                    }
                    const keyHex = hexArr.join('');
                    send({type: "key_found", key_hex: keyHex});
                }
            }
        });
    } else {
        send({type: "error", text: "sqlite3_key signature not found in KernelUtil.dll"});
    }
} else {
    send({type: "error", text: "KernelUtil.dll not loaded in process"});
}
"""


def capture_tim_key(timeout_seconds: int = 60) -> str | None:
    """Attaches to TIM.exe and captures the Msg3.0.db key upon login."""
    tim_pids = []
    for p in psutil.process_iter(['pid', 'name']):
        if p.info['name'] and p.info['name'].lower() in ('tim.exe', 'qq.exe'):
            tim_pids.append(p.info['pid'])

    if not tim_pids:
        print("[!] 未检测到 TIM.exe 运行。请先启动 TIM 客户端。")
        return None

    pid = tim_pids[0]
    print(f"[*] 正在附加至 TIM 进程 (PID: {pid})...")

    captured_key = None
    session = None

    def on_message(message, data):
        nonlocal captured_key
        if message["type"] == "send":
            payload = message.get("payload", {})
            if isinstance(payload, dict):
                if payload.get("type") == "info":
                    print(f"[*] {payload.get('text')}")
                elif payload.get("type") == "key_found":
                    captured_key = payload.get("key_hex")
                    print(f"\n[+] 成功截获 TIM 数据库密钥: {captured_key}")

    try:
        session = frida.attach(pid)
        script = session.create_script(HOOK_SCRIPT)
        script.on("message", on_message)
        script.load()

        print("[*] 探针已就绪！请在 TIM 客户端中执行一次登录或切换账号...")
        start_t = time.time()
        while time.time() - start_t < timeout_seconds:
            if captured_key:
                # Save to DPAPI cache
                cache = DPAPICache()
                cache.save_key("tim_msg3_key", captured_key)
                print(f"[+] 密钥已通过 Windows DPAPI 安全加密存入 .cache/tim_keys.enc")
                return captured_key
            time.sleep(0.5)

        print("[!] 捕获超时（未检测到新的数据库打开事件）。")
        return None
    except Exception as e:
        print(f"[!] 附加/捕获失败: {e}")
        return None
    finally:
        if session:
            try:
                session.detach()
            except Exception:
                pass


if __name__ == "__main__":
    key = capture_tim_key(timeout_seconds=60)
    if key:
        print(f"\nSUCCESS: TIM 密钥捕获完成: {key}")
    else:
        sys.exit(1)
