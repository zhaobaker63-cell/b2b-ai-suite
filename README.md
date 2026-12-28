# b2b-ai-suite｜外贸 B2B 企业级 AI 通用套件

**公司无关、品牌无关、模型无关**的一体化开源套件，把外贸企业 AI 落地所需的三大通用模块收拢在同一个仓库中。

## 架构总览（两大运行块）

| 目录 | 所属块 | 部署位置 | 职责 |
|---|---|---|---|
| **`crm-hub/`** | **CRM 数据块** | 企业主机集中部署 + 远程安全网关 | 只读 CRM 快照、Product RAG 检索、RBAC 权限隔离（`ADMIN`/`SALES`/`PURCHASE`）、审计日志、管理员桌面更新助手 |
| **`business-ai/`** | **业务块（大脑）** | 业务员电脑 / Agent 端 | 客户分析、**客户深度背调**、谈判、Gap 策略、商务写作、风险拦截、工厂沟通、项目推进与 Golden Cases |
| **`local-info-hub/`** | **业务块（信息源）** | **各自电脑本地**只读挂载 | 通用 IMAP 企业邮箱（含收件箱与动态 `\Sent` 已发送识别）、微信、钉钉、QQ/TIM，不走远程网关 |

## 与公司私有版的关系

- 本仓库（**Public**）只包含通用代码、规则、模板与合成示例，**零真实数据库、零客户资料、零公司名、零密钥**。
- 各公司部署时，只需在独立的 **Private** 仓库存放本公司的 `Company Pack`、行业 Profile 与同事客户端接入模板（配合本套件的远程网关使用）。

## 快速上手

1. **企业管理员部署 CRM 数据块**：参见 [`crm-hub/docs/DEPLOYMENT.md`](crm-hub/docs/DEPLOYMENT.md)
2. **业务员挂载本地沟通信息源**：参见 [`local-info-hub/README.md`](local-info-hub/README.md) 与 [`local-info-hub/channels/email/docs/SETUP.md`](local-info-hub/channels/email/docs/SETUP.md)
3. **加载业务 AI 方法与规则**：参见 [`business-ai/README.md`](business-ai/README.md) 与 [`business-ai/INTEGRATION.md`](business-ai/INTEGRATION.md)
