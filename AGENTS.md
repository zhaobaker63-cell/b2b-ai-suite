# AGENTS.md｜首次接入与部署行为总指引

当你（任意 AI Agent）**第一次**在用户的电脑上打开 `b2b-ai-suite` 时，先按本文件判断机器角色与接入步骤，**不要盲目把所有组件都装一遍**。

---

## 第一步：先确认当前电脑是什么角色

如果上下文未说明，先用一句话向操作者确认：
1. **公司主机 / 管理员机（全公司只需 1 台）**：集中存放 CRM 只读快照、Product RAG 数据与模型，运行 `crm-hub` 远程安全网关。
2. **普通同事电脑（每人 1 台）**：**不装** CRM 数据库、**不装**远程网关服务端；只连公司主机的远程网关 + 在本机挂载自己的沟通信息源。

---

## 第二步：按角色引导安装

### A. 普通同事电脑
- **业务 AI 能力**：加载 `business-ai/`（含 `skills/INDEX.md` 中全部业务技能，含 `b2b-customer-due-diligence` 客户深度背调）。
- **个人沟通信息源（本机只读，不走远程网关）**：安装并配置 `local-info-hub/`（微信、QQ/TIM、钉钉、通用 IMAP 邮箱，支持收件箱与动态 `\Sent` 已发送识别）。
- **CRM 远程查询客户端**：仅配置 `crm-hub/gateway/client/mcp_adapter.py` 指向管理员提供的网关地址，并在本机终端运行：
  `python -B crm-hub/gateway/client/bind_department_key.py`

### B. 公司主机 / 管理员机
- 按 `crm-hub/docs/DEPLOYMENT.md` 准备外部数据目录、设置强随机 `GATEWAY_HMAC_SALT` 与 `GATEWAY_MEDIA_REQUIRE_AUTH=true`、用 `manage_keys.py` 为各部门签发独立密钥，再启动 `crm-hub/gateway/server/gateway_server.py`。
- 如管理员需通过图形界面更新 SQL Server 备份，参见 `crm-hub/tools/data-updater-gui/README.md`。

---

## 第三步：遇到未绑定 / 缺凭据时的标准动作

- **邮箱返回 `status: "not_configured"`**：不要当作故障。直接向操作者转述返回中的 `operator_actions`，引导其**本人在终端运行** `python -m channels.email.mailbox_mcp setup`（需本人在邮箱网页端开启 IMAP 并获取授权码/应用专用密码，AI 不会也不得代为申请）。
- **CRM 网关客户端返回 `status: "not_configured"`**：直接向操作者转述 `operator_actions`，引导其向管理员获取网关地址与部门 API Key，并**本人在终端运行** `python -B crm-hub/gateway/client/bind_department_key.py`。
- **绝对安全红线**：
  - 严禁让操作者把邮箱授权码、API Key、密码明文粘贴到聊天框里；
  - 严禁绕过 `crm-hub` 远程网关直接读取 SQLite 数据库文件；
  - 严禁把真实数据库、备份、模型权重、`.local.json`、`config.json` 或私钥提交回 Git 仓库。
