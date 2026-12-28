# enterprise-crm-ai-hub

通用、可脱敏复用的 **CRM 数据块 + 远程 RBAC 安全网关**（公司无关、品牌无关）。

## 在双块架构中的定位

- **CRM 数据块（本仓库）**：集中部署在企业主机上，把只读 CRM 快照、产品知识 RAG、动态分析能力通过 RBAC 安全网关暴露给授权部门（`ADMIN` / `SALES` / `PURCHASE`），所有调用留存审计日志。
- **业务块（独立配合使用）**：
  - 通用业务大脑：`B2B-Trade-Business-AI`
  - 个人本地沟通信息源（微信 / QQ / 钉钉 / 通用 IMAP 邮箱）：`local-info-hub`（只在各自电脑本地只读运行，**不走**本远程网关）

## 目录结构

| 目录 | 说明 |
|---|---|
| `core/` | CRM 只读核心层、动态分析引擎、SQLite 快照后端与 MCP 入口 |
| `rag/` | Product RAG 检索与工具层纯源码（模型权重与知识数据外置） |
| `gateway/server/` | ASGI 安全网关（HMAC-SHA256 鉴权、部门 RBAC、SQLite 审计、静态媒体鉴权） |
| `gateway/client/` | 客户端 STDIO MCP 适配器（Windows Credential Manager 存储密钥） |
| `tools/data-updater-gui/` | 管理员本机 SQL Server 备份 → 只读快照图形化工具（去品牌化） |
| `agent/` | CRM 情报专家 Agent 清单与私有 Skills |
| `supplement/` | 产品信息补充数据契约（不含真实表格） |
| `profiles/demo/` | 脱敏示例 Profile |
| `config/` | 环境变量与客户端接入示例配置 |
| `tests/` | 网关 RBAC / 鉴权 / 无邮箱残留单元测试 |

## 安全声明

本仓库**不包含**任何真实数据库快照、客户/供应商数据、报价、模型权重、API 密钥或私有网络 IP。生产部署时所有敏感路径与密钥均通过环境变量与外部目录注入。
