# 邮箱通道 (email)

通用企业邮箱只读接入（IMAP `EXAMINE` 只读模式，无 SMTP 能力）。

- **配置**：`~/.local-info-hub/config.json`（可用 `MAIL_CONFIG` 覆盖），授权码存 Windows 凭据管理器
- **文件夹**：默认白名单 `INBOX`、`已发送`；`已发送`/`Sent`/`Sent Items`/`Sent Messages` 均映射到 IMAP UTF-7 名称 `&XfJT0ZAB-`
- **工具**：`mail_list_folders` `mail_search` `mail_get_message` `mail_get_attachment` `mail_get_thread`

## 使用

```powershell
# 通过统一 MCP（推荐）
python run_hub_mcp.py --transport stdio

# 或单渠道独立运行
python -m channels.email.mailbox_mcp serve
python -m channels.email.mailbox_mcp check
python -m channels.email.mailbox_mcp setup
```

目录说明：

- `mailbox_mcp/` — 独立可运行的邮件 MCP 包（config / credentials / imap_reader / server / tools / setup_gui）
- `adapter.py` — 把邮件工具接入 `hub` 统一 MCP 的适配器
- `tests/` — 配置校验、凭据、服务端协议单测
- `docs/` — 安全说明、配置指南、工具说明
