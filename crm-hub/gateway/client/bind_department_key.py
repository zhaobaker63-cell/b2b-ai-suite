"""
Interactive Wizard for binding department API Key into Windows Credential Manager.
Verifies connectivity with CRM Data Gateway before persisting.
"""
import sys
import urllib.request
import urllib.error
import json
from credentials import save_gateway_credential, load_gateway_credential, delete_gateway_credential

DEFAULT_SERVER_URL = "http://127.0.0.1:8765"


def verify_key_with_server(server_url: str, api_key: str) -> tuple[bool, str, list]:
    """Perform a probe against remote Data Gateway."""
    url = f"{server_url.rstrip('/')}/v1/tools"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                return True, data.get("role", "UNKNOWN"), data.get("tools", [])
    except urllib.error.HTTPError as e:
        try:
            err_data = json.loads(e.read().decode("utf-8"))
            return False, f"Server rejected (HTTP {e.code}): {err_data.get('detail')}", []
        except Exception:
            return False, f"Server rejected (HTTP {e.code})", []
    except Exception as e:
        return False, f"Connection failed: {str(e)}", []
    return False, "Unknown response", []


def main():
    print("==========================================================")
    print("  Enterprise AI Data Gateway - 一次性部门密钥绑定程序   ")
    print("==========================================================\n")

    current = load_gateway_credential()
    if current:
        print(f"[*] 检测到本机已存在绑定凭据:")
        print(f"    部门身份: {current['role']}")
        print(f"    备注信息: {current['comment']}")
        ans = input("\n是否覆盖重新绑定? (y/N): ").strip().lower()
        if ans != 'y':
            print("[*] 退出配置，保留现有安全凭据。")
            return

    print("请输入配置参数：")
    server_url = input(f"1. CRM 数据网关地址 (按回车默认 {DEFAULT_SERVER_URL}): ").strip()
    if not server_url:
        server_url = DEFAULT_SERVER_URL

    print("\n2. 请选择你的部门身份：")
    print("   [1] 外贸业务员 (SALES)")
    print("   [2] 采购员     (PURCHASE)")
    print("   [3] 管理员     (ADMIN)")
    role_choice = input("请输入序号 (1/2/3): ").strip()
    role_map = {"1": "SALES", "2": "PURCHASE", "3": "ADMIN"}
    selected_role = role_map.get(role_choice, "SALES")

    api_key = input(f"\n3. 请输入分配给 [{selected_role}] 的 API Key: ").strip()
    if not api_key:
        print("[!] 错误: API Key 不能为空！")
        sys.exit(1)

    print(f"\n[*] 正在向网关验证密钥有效性: {server_url} ...")
    ok, role_or_err, tools = verify_key_with_server(server_url, api_key)

    if not ok:
        print(f"[x] 验证失败！服务端拒绝绑定:")
        print(f"    原因: {role_or_err}")
        print("\n[!] 凭据未写入系统，请核对CRM 数据网关地址 及密钥有效性后重试。")
        sys.exit(1)

    if role_or_err.upper() != selected_role.upper():
        print(f"[!] 警告: 你选择的角色是 [{selected_role}]，但该密钥经服务端确认属于 [{role_or_err}]。")
        selected_role = role_or_err.upper()

    print(f"[√] 身份验证通过！")
    print(f"    经网关核验部门: {selected_role}")
    print(f"    该身份可用工具数: {len(tools)} 项")

    save_gateway_credential(api_key, selected_role, server_url)
    print("\n[√] 成功！部门密钥已安全写入 Windows Credential Manager (系统保险箱)。")
    print("[*] 后续 Accio 调用将全自动静默提取，无需再次输入。")


if __name__ == "__main__":
    main()
