---
name: email-query
description: "企业邮箱只读查询指南。安全检索客户往来邮件（收件箱与已发送）、提取海外买家询盘与还价正文、调取合同附件、还原商务谈判对话链。支持国内外主流企业邮箱与个人邮箱。"
---

# email-query

通用企业邮箱只读感知指南。本技能对接经 Windows 凭据管理器加密认证的只读 IMAP 服务，任何支持标准 IMAP 的邮箱均可接入（企业邮箱、自建邮件服务器、个人邮箱）。

## 核心只读工具能力

1. **邮箱结构巡检**：
   - 查看已授权文件夹列表：`mail_list_folders()`（返回 `INBOX`、`已发送`）
2. **轻量级邮件检索（防 Token 爆炸）**：
   - 搜索邮件元数据列表：`mail_search(folder="INBOX", query="...", limit=20)`
   - 查已发邮件：`mail_search(folder="已发送", query="...", limit=20)`
   - 默认仅返回发件人、主题、时间、大小等轻量摘要，不含正文。
3. **精准调取邮件正文**：
   - `mail_get_message(folder="INBOX", uid=...)`，超长自动截断保护。
4. **附件安全提取**：
   - `mail_get_attachment(folder="INBOX", uid=..., part=...)`，默认落盘临时文件并返回路径。
5. **商务对话链还原**：
   - `mail_get_thread(folder="INBOX", message_id="<...>")`，聚合收发往返线程。

## 使用要点

- 查找“我们发给客户的报价/回复”时，用 `folder="已发送"`；找客户来信时用 `folder="INBOX"`。
- 需要完整谈判脉络时，先 `mail_search` 拿 UID，再 `mail_get_thread`。

## 邮箱尚未适配时（首次使用 / 换电脑）

若 `mail_*` 工具返回 `status: "not_configured"`，说明本机还没有完成邮箱只读授权。不要当作报错，直接向操作者转述返回中的 `operator_actions`：

1. 在项目根目录打开终端，运行 `python -m channels.email.mailbox_mcp setup`（或双击 `channels/email/launcher/一键配置.bat`）；
2. 输入邮箱地址与 IMAP 服务器地址（任意支持 IMAP 的邮箱，端口一般 993/SSL）；
3. 输入客户端授权码 / 应用专用密码（仅保存到 Windows 凭据管理器）；
4. 运行 `python -m channels.email.mailbox_mcp check` 验证只读连通；
5. 操作者确认完成后，重新调用 `mail_list_folders` 即可。

详细说明见 `channels/email/docs/SETUP.md`。

## 严格安全底线

- 协议底层强制 IMAP `EXAMINE` 只读模式与 `BODY.PEEK`，绝不将邮件标记为已读；
- 无 SMTP 组件，无法发送、回复、转发或删除邮件；
- 授权码仅存于 Windows 凭据管理器，明文不落盘。
