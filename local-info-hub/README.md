# Local Info Hub · 本地信息源中枢

一个项目、一个 MCP 入口、一个 Accio 插件，把本机的 **企业邮箱、微信、钉钉、QQ/TIM** 统一成 AI 可调用的本地只读信息源。

- **单项目多渠通道**：`channels/` 下每个渠道一个独立目录（provider / crypto / parser / tests 自包含）
- **统一 MCP 服务**：`run_hub_mcp.py` 暴露 20 个只读工具（1 个体检 `hub_get_status` + 5 个 `mail_*` + 7 个 `im_*` + 7 个 `wechat_*` 兼容别名）
- **自动发现**：运行时自动扫描所有盘符、Windows 文档目录与常见安装位置，定位微信 / 钉钉 / QQ-TIM 的本地数据目录，无需手工配置路径
- **未适配即引导**：邮箱未配置或未授权时，`mail_*` 返回 `status: "not_configured"` 及分步授权指引，AI 可直接转述给操作者
- **单插件四技能**：`plugins/local-info-hub` 内含邮箱 / 微信 / 钉钉 / QQ-TIM 四个 skill
- **只读安全**：IMAP `EXAMINE` + `BODY.PEEK`；本地库零锁只读解析；无任何发送/修改能力；数据零出网
- **可移植**：全部路径相对项目根解析，无硬编码绝对路径，换一台 Windows 电脑复制即可用

---

## 目录结构

```text
LocalInfoHub/
├── run_hub_mcp.py            # 统一 MCP 入口（stdio）
├── hubctl.py                 # 命令行入口：sync / status / channels / doctor
├── hub/                      # 统一内核
│   ├── paths.py              # 路径解析（支持环境变量覆盖）
│   ├── base.py               # BaseChannelProvider 抽象 + 标准数据类
│   ├── registry.py           # 渠道注册表
│   ├── dpapi.py              # Windows DPAPI 密钥缓存（微信/QQ 共用）
│   ├── sync_engine.py        # 多平台增量同步引擎（300s 重叠窗口）
│   ├── mcp_server.py         # 统一 MCP 服务（邮箱 + 三渠道 IM）
│   ├── cli.py / doctor.py    # 命令行与体检
│   └── storage/              # SQLite 仓库 + FTS5（schema.sql / database.py）
├── channels/
│   ├── email/                # 邮箱通道（IMAP 只读）
│   │   ├── mailbox_mcp/      # 独立可运行的邮件 MCP 包（含已发送修复）
│   │   ├── adapter.py        # 接入 hub 统一 MCP 的适配器
│   │   ├── run_mcp.py        # 邮箱单渠道独立入口
│   │   └── tests/ docs/ examples/ launcher/
│   ├── wechat/               # 微信通道
│   │   ├── provider.py  core/  parser/  tests/
│   ├── dingtalk/             # 钉钉通道
│   │   ├── provider.py  crypto.py  parser.py  tests/
│   └── qq_tim/               # QQ/TIM 通道
│       ├── provider.py  crypto.py  parser.py  key_capture.py  tests/
├── plugins/
│   └── local-info-hub/       # Accio 单插件（plugin.json + prompt.md + 4 个 skills）
├── scripts/
│   ├── install.py            # 一键注册 MCP + 安装插件 + 绑定智能体（支持 --dry-run）
│   └── schedule_task.ps1     # 每小时增量同步计划任务
├── tests/verify_all.py       # 端到端验收探针
├── data/                     # 运行时数据（local_hub.db，git 忽略）
└── .cache/                   # DPAPI 密钥缓存与临时快照（git 忽略）
```

## 快速开始（新电脑）

```powershell
# 1) 创建虚拟环境并安装依赖
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2) 体检（检查本机各客户端数据是否可发现）
.\.venv\Scripts\python.exe hubctl.py doctor

# 3) 同步（客户端未启动自动跳过；--force 强制）
.\.venv\Scripts\python.exe hubctl.py sync --platform all
.\.venv\Scripts\python.exe hubctl.py status

# 4) 注册到 Accio Work（MCP + 插件 + 全部智能体绑定）
.\.venv\Scripts\python.exe scripts\install.py --dry-run   # 先预演
.\.venv\Scripts\python.exe scripts\install.py
.\.venv\Scripts\python.exe scripts\install.py --register-task   # 可选：每小时同步

# 5) 验收
.\.venv\Scripts\python.exe tests\verify_all.py
```

### 邮箱通道首次配置

邮箱配置与凭据独立于项目目录，换机器后需重新配置一次：

```powershell
.\.venv\Scripts\python.exe -m channels.email.mailbox_mcp setup   # 生成 ~/.local-info-hub/config.json 并写入 Windows 凭据管理器
.\.venv\Scripts\python.exe -m channels.email.mailbox_mcp check   # 验证只读连通性
```

配置文件路径可用环境变量 `MAIL_CONFIG` 覆盖。

## 统一 MCP 工具清单（20）

| 渠道 | 工具 |
| :--- | :--- |
| 体检 / 自动发现 | `hub_get_status`（各渠道本地目录发现结果、客户端在线状态、邮箱授权状态、下一步指引） |
| 邮箱（收件箱 + 已发送） | `mail_list_folders` `mail_search` `mail_get_message` `mail_get_attachment` `mail_get_thread` |
| 微信 / 钉钉 / QQ-TIM | `im_search_messages` `im_find_media` `im_list_sessions` `im_list_contacts` `im_get_chat_history` `im_trigger_sync` `im_get_sync_status` |
| 微信兼容别名 | `wechat_search_messages` `wechat_find_media` `wechat_list_sessions` `wechat_list_contacts` `wechat_get_chat_history` `wechat_trigger_sync` `wechat_get_sync_status` |

`im_*` 工具通过 `platform` 参数区分渠道：`all` / `wechat` / `dingtalk` / `qq`。

### 新电脑首次使用

1. AI 调用 `hub_get_status` → 自动发现本机微信 / 钉钉 / QQ-TIM 数据目录；若客户端未启动或未登录，会返回对应指引。
2. 邮箱若尚未授权，`mail_*` 返回 `status: "not_configured"` 及 `operator_actions`（运行 `python -m channels.email.mailbox_mcp setup` 输入邮箱、IMAP 服务器、授权码），完成后重试即可。

## 环境变量（可选）

| 变量 | 作用 | 默认值 |
| :--- | :--- | :--- |
| `LOCAL_HUB_DATA_DIR` | 数据目录 | `<root>/data` |
| `LOCAL_HUB_CACHE_DIR` | 缓存目录 | `<root>/.cache` |
| `LOCAL_HUB_DB_PATH` | 仓库数据库路径 | `<data>/local_hub.db` |
| `MAIL_CONFIG` | 邮箱配置文件路径 | `~/.local-info-hub/config.json` |

## 各渠道数据来源与解密方式

| 渠道 | 本地数据 | 机制 |
| :--- | :--- | :--- |
| 邮箱 | IMAP 服务器（只读） | `EXAMINE` 只读打开，`BODY.PEEK` 取信；授权码存 Windows 凭据管理器 |
| 微信 4.x | `xwechat_files/*/db_storage` | 进程内存扫描取 SQLCipher 密钥（HMAC 校验）+ DPAPI 缓存；零锁只读；zstd 解压 |
| 钉钉 | `DingTalkFiles/<uid>_v2|v3/DBFiles` | `MD5(uid)[:16]` 派生密钥 + AES-128-ECB 4096B 页解密；128 个 `tbmsg_*` 分片 |
| QQ/TIM | `Tencent Files/<uin>/Msg3.0*.db` | XXTEA(btea) 8192B 页解密；优先索引库 `Msg3.0index.db`，回退 `Msg3.0.db` |

## 安全边界

- 全链路只读：不发送、不回复、不转发、不删除、不标记已读、不修改任何原始数据
- 数据仅存本机 `data/local_hub.db`，不上传任何第三方
- 所有密钥/授权码只存 Windows 凭据管理器或 DPAPI 加密文件（`.cache/*.enc`）
- `.cache/`、`data/`、`.venv/`、`.migration-backup/` 已加入 `.gitignore`

## 测试

```powershell
.\.venv\Scripts\python.exe channels\wechat\tests\test_wechat.py
.\.venv\Scripts\python.exe channels\dingtalk\tests\test_dingtalk.py
.\.venv\Scripts\python.exe channels\qq_tim\tests\test_qq.py
.\.venv\Scripts\python.exe -m unittest discover -s channels\email\tests -p "test_*.py"
.\.venv\Scripts\python.exe tests\verify_all.py
```

## 架构说明

本项目由早期三个独立模块（邮箱 MCP、邮箱插件、三渠道 IM 中枢）合并重构而来：

1. 邮箱通道不再绑定特定服务商：任何支持 IMAP 的企业邮箱/个人邮箱均可接入，文件夹、主机、端口全部由配置决定。
2. 邮箱“已发送”支持（`_resolve_folder` 别名映射、`\Sent` 识别、白名单互认）位于 `channels/email/mailbox_mcp/imap_reader.py`。
3. 钉钉通道拆出 `crypto.py`（AES 页解密）与 `parser.py`（消息解析）；QQ/TIM 通道拆出 `crypto.py`（XXTEA 页解密）与 `parser.py`（TLV 解码）。
4. 微信 `core/` 与 `parser/` 收归 `channels/wechat/`；DPAPI 缓存抽到 `hub/dpapi.py` 供多渠道共用。
5. 统一仓库数据库为 `data/local_hub.db`，首次运行自动建库；`hubctl.py sync` 负责全量/增量同步。
6. `scripts/install.py` 会把 Accio Work 中的 MCP 与插件统一注册为 `local-info-hub`，并清理旧版遗留条目。
