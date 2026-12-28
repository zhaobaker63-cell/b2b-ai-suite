# 📖 邮箱通道配置与使用指南

适用于任何支持 **IMAP** 的邮箱服务（企业邮箱、自建邮件服务器、个人邮箱均可）。

---

## 准备工作

1. 确认你的邮箱服务商已开启 IMAP 访问，并获取 **IMAP 服务器地址**（例如 `imap.example.com`，端口通常为 993/SSL）。
2. 生成 **客户端授权码 / 应用专用密码**（多数邮箱在网页端「设置 → 安全设置 / 客户端设置」中生成）。若服务商仍允许账户密码登录 IMAP，也可直接使用账户密码。

---

## 极简部署流程（Windows）

1. 下载本项目并解压到任意目录。
2. 双击打开 `channels/email/launcher/一键配置.bat`（或在项目根目录运行 `python -m channels.email.mailbox_mcp setup`）。
3. 按照提示依次输入：
   - 邮箱地址（例如 `yourname@company.com`）
   - IMAP 服务器地址（会按域名给出常见预设，也可手动输入任意 IMAP 主机）
   - 授权码（输入时屏幕不回显，属正常安全机制）
4. 程序自动进行只读握手测试，看到 `✅ 连接成功` 即配置完成。授权码写入 Windows 凭据管理器，配置文件写入 `~/.local-info-hub/config.json`（可用环境变量 `MAIL_CONFIG` 覆盖）。

---

## 自检验证

双击 `channels/email/launcher/一键测试连接.bat`，或运行：

```powershell
python -m channels.email.mailbox_mcp check
```

输出类似：

```text
✅ 连接验证成功！
• 邮箱: yourname@company.com
• 主机: imap.example.com:993
• 可读文件夹: ['INBOX', '已发送']
```

---

## 接入各大 AI 平台

### 1. Codex

编辑 `~/.codex/config.toml`，在最底部添加：

```toml
[mcp_servers.email]
command = "python"
args = ["-m", "mailbox_mcp", "serve"]
```

### 2. Accio 桌面工作台

推荐直接使用项目根目录的 `scripts/install.py` 一键注册统一 MCP（`local-info-hub`）。
如只需邮箱单渠道，可在自定义 MCP 服务中添加：

- 命令: `python`
- 参数: `-m mailbox_mcp serve`

### 3. WorkBuddy

在工作空间「插件/MCP 管理」中添加：

- Transport: `stdio`
- Command: `python`
- Arguments: `-m mailbox_mcp serve`

### 4. DeepSeek Harness

```bash
python -m mailbox_mcp serve
```
