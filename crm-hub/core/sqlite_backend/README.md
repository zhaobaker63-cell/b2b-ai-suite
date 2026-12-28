# SQLite 查询后端 V1.0

SQLite 是标准 CRM MCP 的默认查询后端。SQL Server 负责从 .bak 恢复并提供已审核的本地只读副本，另有显式维护和回退入口。首次启动需要已经发布的真实 SQLite 快照。缺失时启动失败并提示运行更新程序。

```mermaid
flowchart LR
    B[原有备份目录] --> R[原有手动更新及 SQL Server 恢复]
    R --> S[已验证的本地 READ_ONLY SQL 副本]
    S --> E[专用读取账号提取审核投影]
    E --> I[SQLite 转换及校验]
    I --> P[原子发布 SQLite 快照]
    S --> Q[SQL Server Repository]
    P --> L[SQLite Repository]
    Q --> D[原有 DataService 与业务规则]
    L --> D
    D --> M[原有 21 项 MCP 工具]
```

## 首次生成及检查

在项目根目录运行。默认状态目录是 `private/sqlite-v1`。首次转换要求本机 SQL Server 运行、已发布本地只读副本和可用的现有专用账号。

```powershell
.\.venv\Scripts\python.exe -m sqlite_backend import
.\.venv\Scripts\python.exe -m sqlite_backend status
.\.venv\Scripts\python.exe -m sqlite_backend check
```

`status` 显示活动快照 ID、来源、行数和生成时间。`check` 核对文件 SHA-256 和 SQLite 完整性。转换或校验失败时现有活动指针保持原状。重复转换已发布的同一版本会核验后跳过。

## 日常查询和原入口

```powershell
# SQLite 的本地 STDIO 入口。用于现有类型的 MCP 客户端。
.\.venv\Scripts\python.exe -m sqlite_backend serve
# Codex、Accio 现有 CRM 注册使用的入口，默认 SQLite。
powershell.exe -NoProfile -File scripts/start-reader.ps1
# 专用身份的 SQL Server 维护入口。
powershell.exe -NoProfile -File scripts/start-reader.ps1 -Action SqlMcp
```

SQLite STDIO 使用同一 MCP Adapter、输入 Schema 和查询凭证。读取连接使用 `mode=ro`、`query_only`、`trusted_schema=OFF`，查询来自固定模板。SQLite 源文件和元数据只写入项目 `private/sqlite-*` 目录，发布后文件设为只读。任务可复用 `task_id` 固定原快照，旧文件保留。状态工具仍返回原键，读取身份与引擎版本显示 SQLite，凭证中的数据库版本对应 SQL 源。

具备发布账号文件权限的客户端仍需要现有工作区隔离。Windows 只读文件属性可以被有权修改属性的主体更改。部署时应将写入权限限制在可信更新进程，并使用操作系统或平台隔离阻止 Agent 直接访问敏感目录。当前改造只开放已有 MCP 工具。

## 更新和回退

把下载完成的 .bak 放在原配置的备份目录，双击 `手动更新CRM 数据.bat`。程序使用 `private/sqlite-v1`，也可在 `private/manual-update.json` 用 `sqlite_catalog_dir` 指定私有目录，日常入口读取同一配置。程序完成原 SQL 校验和发布后再转换，报告分别记录两步。SQLite 失败时保留此前指针，已处理的 .bak 可用于重试而无需重复恢复。旧备份与旧文件保留。

更新程序会借用运行中的本地 SQLEXPRESS。若服务已停止，有 Windows 启停权限的运行会话可以临时启动并在更新后停止本次启动的实例。原本运行的实例由原维护流程管理。日志分别记录发布结果和服务状态。

```powershell
.\.venv\Scripts\python.exe -m sqlite_backend rollback
.\.venv\Scripts\python.exe manual_update.py --sqlite-rollback
# 可指定此前已验证并发布的快照。
.\.venv\Scripts\python.exe -m sqlite_backend rollback --snapshot-id <snapshot_id>
```

回退只改 SQLite 活动指针。SQL 回退继续走原程序。两个后端使用独立活动目录，失败时可按各自的入口诊断。本轮仅接入原项目手动更新，已打包桌面助手的独立状态目录和安装包保持原版本。

## 全历史单据关联

在本机维护窗口执行 `scripts/export-crm-history.ps1`，从已恢复并核验的本地只读副本补提取历史键。该脚本用 Windows 操作员身份做固定 SELECT，临时启动的实例会在导出完成后停止。日常查询继续使用原来的只读入口。

```powershell
.\runtime\crm-venv\Scripts\python.exe -B -m sqlite_backend import --require-history
.\runtime\crm-venv\Scripts\python.exe -B -m sqlite_backend check
```

关联版使用同一份CRM 备份和新的 SQLite 版本号，旧任务仍可回查原版本。发布后重新连接 `crm-ai-bridge-real`，用 `query_business_history` 按客户、货号对应的CRM 产品 ID、采购承接方、品类、单据 ID 或期间组合查询。客户实购用 `kind=purchase` 和 `released_only=true`。批量查询默认返回 `summary`，按 `line_id` 查询默认返回 `full`，也可用 `detail` 指定。`limit` 为每页最多返回的行数。明细较长时会提前分页，将 `next_after_line_id` 用作下一页的 `after_line_id`，直至 `has_more=false`。若 `scope_unresolved_product_rows` 大于零，按产品过滤后的空结果仍有待核实记录。

已核实的 `product.rag_source` 提供 `source_id` 和 `external_id`。把两者作为 Product RAG `search_products` 的精确条件，可以处理重复或空货号。原始单据、配件、独立采购和冲突记录均保留其证据。已发布关联版之后的手动更新会对新备份做同样的历史提取及校验。

## 数据与验证

- 投影来自现有审核 SQL、专用身份和冻结证据。保留源文档键、行键和主体键，并索引主体、日期和关联键。日常模板对投影做参数化筛选。
- SQLite STRICT 的 ANY 列保持整数、文本和 NULL。ODBC Decimal 以十进制字符串保留精度，日期时间以 ISO 保存，空文本保持原值。SQLite 统计使用 Decimal 聚合和现有 Python 排名。专用关系阻塞保持 `RELATIONSHIP_UNVERIFIED`。
- 按采购日期和下发明细确定实际订单范围。客户按已下发份额分摊的原币销售额排名，工厂按对应采购明细的人民币金额排名。全掌、3/4、半垫、前掌、后跟、足弓和含示例品类套装沿用冻结的 2026Q3 审核范围。
- 转换时核对源与 SQLite 的行数、SHA-256、唯一索引、文档与采购归属关系、原 SQL 季度和工厂聚合。离线转换使用独立的 15 秒连接、30 秒单次 SQL 查询和 15 分钟总预算。日常业务查询的 5 秒守卫保持。
- 新旧 MCP 对照使用 `python -m sqlite_backend.acceptance`。停服验证使用 `--sqlite-only --require-sql-stopped`，验收程序检查服务状态和进程模块。在已授权的 Accio Desktop 工具会话用 `python -m sqlite_backend.accio_acceptance --cli <本机已安装的CLI>` 验证注册。真实业务与性能证据留在私有目录。
- 文本检索使用 Windows zh-CN NLS 对齐本机 SQL `Chinese_PRC_CI_AS`。排序权重表版本差异可能影响罕见 Unicode 边界，详见验收报告。
