# Product RAG V2 整合与运行说明

本扩展保留 01–07、Profiles、Product_KB、原 Excel/CSV 流程与 e5/FAISS 检索。新增上游来源治理及独立知识版本，不重写检索引擎，不改桌面更新助手。

## 1. 架构与模块边界

~~~mermaid
flowchart TD
    C[本地授权 CRM READ_ONLY 副本] --> M[CRM 产品源 MCP]
    M --> A[CRM Source Adapter]
    A --> S[完整快照及 Staging]
    S --> D[稳定身份、字段所有权、三方差异]
    D --> K[候选 Product_KB]
    H[人工知识及审核] --> K
    K --> I[既有 04 e5 / FAISS]
    I --> V[KB 与索引一致版本发布]
    V --> R[05 Retrieval Tool]
    R --> G[06 Agent / 本地 STDIO]
~~~

data_sources/crm_mcp.py 是来源适配；engine.py、ownership.py、storage.py、knowledge.py 不含CRM SQL。物理表列和审核 SELECT 留在 CRM AI Bridge。原 adapters 继续负责 Agent 平台，sync 继续负责发布文件校验。

## 2. 独立部署

使用独立 Python 环境，安装 03-data-management/runtime/requirements.txt、04-search/runtime/requirements.txt、data_sources/requirements.txt。MCP 限定为 1.x，以保留 FastMCP；固定模型仍为 multilingual-e5-small，384 维、CPU。

Product_Data 和模型放在源代码仓库之外。CLI 拒绝在源码仓库内保存真实数据。源配置只指定 source_id、command、args、cwd，不保存 SQL 密码。示例见 data_sources/crm-source.example.json，实际路径写本机私有配置。

~~~text
Product_Data/
  active.json
  _models/multilingual-e5-small/
  _Sync/<run>/source-snapshot.json
  _Sync/<run>/report.json
  _generations/<generation>/
    Product_KB/
    Manual_Knowledge/entries.json
    Search_Index/
    _State/{entities,baselines,sources,exceptions,change-set}.json
    manifest.json
~~~

CRM 产品源使用既有专用 Windows 读取身份启动器的 ProductMcp 分支。RAG 不配置数据库权限，不改 SQL 认证模式，不重启服务。

## 3. 产品读取及字段映射

每次读取固定同一 task_id/snapshot_id；逐页校验主键递增、唯一、游标推进、结束标记及总数。规格仅接收确实关联现有产品的行。图片按二进制格式和 SHA256 校验后保存。

| 来源 | RAG 字段 | 边界 |
|---|---|---|
| 产品主键 | CRM_Source.external_id → 内部 ProductID | 持久映射，不凭名称自动合并 |
| 产品编号 | SKU_ID 及历史来源记录 | 不假设唯一；改号及重建进入审核 |
| 产品名称 | Product_Name | CRM 所有 |
| 已关联规格 | Specifications | 原文保存，不据此认证性能或当前价格 |
| 默认缩略图 | Main_Image | 明确是数据库缩略图，不冒称原图文件 |
| 状态代码 | Source_Status | 保留原值，未确认前不猜停用含义 |
| 已审核当前报价 | Factory_Offers | 必须有 OfferID、工厂、币种、单位、审核时间和来源 |
| 历史采购/成本字段 | 原始暂存与未映射规格上下文 | 不作为当前工厂报价或 MOQ |

没有有效 Factory Offer 的源产品使用显式 Knowledge_Only 基础档案，factory_offer 返回 null，仍能按 ID、名称、规格和语义查询。原版 SKU＋Factory Offer 检索保持兼容。未验证分类的产品保留“未分类”，不会把全部 CRM 产品假定为示例品类。

## 4. 字段所有权

每个维护字段记录 field_name、owner、source、update_policy、verification_status、last_updated_at。未知字段和 Markdown 保留。既有无来源数据默认受保护，不能被 CRM 自动认领。

L 为上次源值，C 为当前本地值，N 为新源值。只在 owner 允许且 C 仍匹配 L 时应用 N；源未变化时保留人工修改，两侧同时变化及人工锁定进入异常队列。源缺值或 null 不清空已有知识。

人工 Knowledge_Entries 具有版本、历史和审核状态。AI 来源内容不能直接批准；只有 approved 且未删除的条目进入语义检索。原始 Markdown 和未知扩展不会被自动当作已认证产品事实。

源缺行不自动删除。改号、可能重建、图片失败、映射不确定分别记录。只有已验证的停用事件才隐藏档案；当前CRM 适配器不从未知状态代码制造停用事件。

## 5. 全量与后续同步

~~~shell
python -m data_sources.cli --root <外部数据目录> --model-dir <本地e5目录> sync --source-config <私有源配置>
python -m data_sources.cli --root <外部数据目录> verify
~~~

首次接收完整产品清单；后续采用完整快照差异比较，不假设存在可靠增量或删除日志。内容相同则 NO_CHANGE，人工知识变化不会导致重复创建产品。

单写入锁保护候选生成、索引和发布。复制上一版本后处理差异，沿用既有 04 索引器及向量复用，整体验证后原子替换活动指针。原数据库、旧知识版本和旧索引保留。查询先固定一个版本再读取文件，失败候选不切换。进程异常遗留锁时停止新写入，不猜测恢复安全性。

报告包括时间、源版本、产品总量、新增、更新、未变、停用、失败、字段冲突、人工知识保留及索引状态。原始快照和报告仅在外部私有数据目录。

## 6. 人工知识维护

~~~shell
python -m data_sources.cli --root <数据目录> --model-dir <e5目录> knowledge --product-id <内部ID> --actor <操作者> --text <知识>
python -m data_sources.cli --root <数据目录> --model-dir <e5目录> knowledge --product-id <内部ID> --actor <人工审核者> --action approve --entry-id <知识ID>
python -m data_sources.cli --root <数据目录> export --output <新的私有导出文件>
~~~

支持 add、edit、delete、approve、body。删除采用历史可追溯的软删除；编辑按显式状态重新审核；正文独立保留历史。导出包含全部 frontmatter 与正文，不覆盖已有导出文件。

### 给现有CRM 产品补资料

使用「产品知识补充表」可以在 Excel 批量填报。先在「填写区」填写产品编号、补充说明及填写人。已核实报价可填写在「报价选填」。保存 Excel 后，从项目根目录双击 `导入产品补充表.bat` 并选中保存的文件。导入窗口会显示成功提示，或指出需要修改的工作表和行。填写示例和CRM 编号对照在同一个工作簿。

从项目根目录双击 `手动补充产品知识.bat`，输入CRM 产品编号、补充说明和填写人，确认后发布。相同编号有多个产品时，按显示的产品名称和CRM 产品 ID 选择。填写依据后可选现有的功能和场景标签。

人工内容单独保存在活动发布版本的 `Manual_Knowledge/entries.json`。每条记录保留产品编号和来源身份，索引构建时与 `Product_KB` 的CRM 资料关联。新CRM 快照更新时会保留已保存的补充资料。

批量填报可用本地 UTF-8 JSON 文件。下面是填写示例，产品编号和内容均需换成实际资料。

```json
[
  {
    "sku": "替换为CRM 产品编号",
    "source_id": "crm-local-products",
    "text": "填写样品试穿观察、原厂规格里的卖点或使用场景",
    "attributes": {
      "Function_Tags": ["缓震"],
      "Scenario_Tags": ["长时间站立 / 工作"],
      "Performance_Attributes": {"Cushioning": 4}
    },
    "evidence": "填写规格号、实际试穿记录或测试报告的出处"
  }
]
```

无资料的维度可以省略。功能、场景、特殊属性和性能值使用当前 Product Profile 的词表和量表。自然语言说明可以写具体的使用体验。人工确认的批次可一次提交并发布。

```powershell
$projectRoot = 'E:/DAI ProjectsCRM AI Bridge'
$dataRoot = Join-Path $projectRoot 'private/product-rag-v2/Product_Data'
Set-Location -LiteralPath (Join-Path $projectRoot 'private/worktrees/product-rag-v2')
& (Join-Path $projectRoot 'runtime/rag-venv/Scripts/python.exe') -B -m data_sources.cli `
  --root $dataRoot --model-dir (Join-Path $dataRoot '_models/multilingual-e5-small') `
  knowledge --file (Join-Path $projectRoot 'private/产品补充.json') --actor '填报人' --review-status approved
```

编号在同一来源内重复时，可在 JSON 条目加 `external_id` 指定CRM 产品 ID。也可继续使用之前返回的 `product_id`。使用默认 `pending` 可先保存待审。返回的 `entry_id` 可用于 `approve` 或 `edit`。正式检索读取已确认的条目，每个条目保留填报人和依据。重复提交完全相同的新增资料沿用已有条目。

需要登记实际工厂报价时，可以在一条独立补充里填写 `offer`，字段使用 `Factory_Name`、`Price`、`Currency`、`Unit`、`Price_Term`、`Verified_At` 和可选的 `MOQ`。`Verified_At` 用 `YYYY-MM-DD`，报价口径注明适用的数量档、散装或包装方式等影响可比性的条件，`evidence` 填对应报价依据。更新已有报价可按 `entry_id` 编辑。相对价格只使用币种、计价单位和报价口径一致的已审核方案。

## 7. 无损维护、Excel/CSV 与迁移

knowledge_document.py 保留未知嵌套字段、日期、工厂扩展及 Markdown。重复 YAML 键会拒绝读取，避免静默丢失。旧维护流程增加预览哈希、字段差异、整批备份及失败还原。

原表格导入仍生成原候选；版本化知识库的提交会经候选、校验、索引及发布流程，不直接改已发布目录。人工导入不能覆盖 CRM 所有字段。旧删除入口不能直接修改已发布版本或删除 CRM 管理记录。

旧库可通过 data_sources.migration.migrate_legacy(root, builder) 迁移。迁移复制数据并分配受保护内部身份，原文件和正文保留，不通过名称或相似 SKU 自动绑定到 CRM。

发现独立旧库时，可执行 python -m data_sources.import_library --source <旧Product_Data> --root <新Product_Data> --model-dir <e5目录>。导入前后核对原文件哈希，保留旧字段、图片和正文；与 CRM 编号相同的旧档案记录关联候选，不自动合并。原有报价注明 legacy 来源及当前有效性未核定。

## 8. 检索接口

~~~shell
python 05-retrieval-tool/runtime/mcp_server.py --root <数据目录> --model-dir <本地e5目录>
~~~

提供 search_products(request, limit) 和 get_product_knowledge(product_id)，均为只读 STDIO 工具。发现目录提供实际 Search_Request Schema：自由描述使用 semantic_query，精确条件使用 hard_conditions，可选 soft_conditions、priority、product_category。

明确的标签用 `hard_conditions` 里的 `eq` 查询。仅按标签或产品身份查询时，省略 `semantic_query` 就走轻量路径。模糊需求用 `semantic_query` 搜CRM 规格、说明和已审核人工资料。可以同时保留明确的硬条件，并把偏好写进 `soft_conditions` 或 `priority`。精确标签没有命中时返回空结果。回答要引用产品档案里的实际规格或人工依据。

结果包含 ProductID、产品名、SKU、图片引用、基础规格、已审核人工知识、匹配理由、来源、更新时间及审核状态。有效工厂方案附币种、单位、来源及审核时间；未知价格和 MOQ 不补造。

本机 Windows 实测发现异步运行中首次加载 FAISS 原生库可能阻塞，因此在 STDIO 事件循环开始前预热原生库和模型，并复用模型。未关闭任何安全保护。

## 9. Agent 路由

- 产品知识：只调用 RAG。
- 客户、报价、合同和采购业务：调用 CRM MCP。
- 综合问题：分别调用两者并保留来源和版本，不能推断推荐产品就是该客户买过的产品。
- RAG 不承担客户交易分析，CRM MCP 不承担产品语义推荐。
- 本轮不部署 Accio Work；任何支持本地 STDIO 的平台可复用接口。

## 10. 测试与验收证据

~~~shell
python -m unittest discover -s 07-tests/runtime -p "test_*.py"
python 07-tests/runtime/real_v2_acceptance.py --root <数据目录> --model-dir <e5目录> --source-config <源配置> --sql-evidence <独立SQL核对文件> --evidence <私有报告目录>
~~~

受控夹具覆盖更新、未知字段、正文、ID 异常、图片/价格、当前方案凭证要求、停用/缺失、审核历史、回滚及真实 XLSX 文件读写。受控变更通过不等于已经收到新版真实备份。

真实脚本实际调用 CRM MCP，核对分页和映射，并与专用身份独立 SELECT 的全量名称、编号和图片哈希比较；实际补充待审知识、重复读取真实源，再用真实 e5/FAISS 和 RAG MCP 查询。源 MCP 进程关闭后 RAG 继续运行。

真正 Codex Agent 调用另保留事件证据，不以 MCP 客户端或进程退出码代替。全部跳过的回归不再判成功。真实测试用例、商业数据和 Agent 转录不得提交 Git。

## 11. 版本和客观限制

CRM 与 RAG 保持独立 Git、运行环境和发布周期。桌面助手 1.1.0 不因本次整合改变。

换新恢复副本前应检查新增产品源列与专用身份权限。旧企业恢复适配包只含旧查询字段时，可能缺少产品/图片列；RAG 不会自动扩大权限。

当前报价有效性、币种/单位语义、原始状态代码、原图文件及更新版本的真实备份，均需实际证据。没有证据时保持未映射，不能以历史采购记录替代。
