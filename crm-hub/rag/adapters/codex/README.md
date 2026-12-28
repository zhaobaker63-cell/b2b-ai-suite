# Codex Adapter

## V2 本地 RAG MCP

在本机私有 MCP 配置中，command 指向 RAG Python，args 指向 05-retrieval-tool/runtime/mcp_server.py 并传 --root、--model-dir，cwd 为 RAG 源码目录。首次启动会预热本地模型，startup_timeout_sec 建议为 60，tool_timeout_sec 为 120。保留既有 CRM 注册，不替换 synthetic。

工具为 search_products 和 get_product_knowledge。请求 Schema 在发现时提供；自然语言使用 request.semantic_query。日常产品检索只走 RAG，交易信息另走 CRM。可以用只读沙箱的 codex exec 临时配置验收，记录实际 mcp_tool_call 事件，不把 Python 客户端当成 Agent。无需改全局审批策略或绕过沙箱。

配置语法参考 [官方 MCP 文档](https://learn.chatgpt.com/docs/extend/mcp?surface=cli) 与 [非交互模式](https://learn.chatgpt.com/docs/non-interactive-mode)。本项目业务边界见 [V2 整合说明](../../docs/V2_INTEGRATION.md)。


本目录用于 Codex 的平台适配。

## 适配原则

Codex 只作为运行或交互外壳。

核心产品能力仍来自：

```text
01 Schema
02 Taxonomy & Rules
03 Data Management
04 Search
05 Retrieval Tool
06 Agent
07 Tests
```

## 统一接口

平台侧只需要完成：

```text
用户输入
→ 转交 05 Retrieval Tool
→ 使用统一 Search_Request
→ 接收统一 Search_Result
→ 由 06 Agent 组织最终回答
```

明确维护请求则转入 03 Data Management。

## 禁止

- 在本适配层重新定义产品 Schema
- 在本适配层重新维护标签规则
- 在本适配层自行写另一套排序逻辑
- 将平台专属配置写进 01～07 核心模块

## 当前状态

预留适配目录。

具体安装、插件、Skill、MCP、API 或运行配置，等实际部署到 Codex 时再按平台能力补充。
