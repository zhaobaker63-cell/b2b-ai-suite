---
name: wechat-query
description: "个人微信本地数据只读检索指南。安全检索微信历史消息、定位接收的合同与文件路径、查询通讯录与最近会话、执行按需增量更新。"
---

# wechat-query

个人微信本地数据只读感知指南。数据来自本机微信 4.x 加密数据库（只读解密 + 统一仓库 + FTS5 全文索引）。

## 核心工具

1. **全文检索**：
   - `im_search_messages(query="...", platform="wechat", talker="...", limit=30)`（或 `wechat_search_messages`）
2. **本地文件定位**：
   - `im_find_media(query="...", platform="wechat", kind="file", limit=20)`
3. **通讯录与会话**：
   - `im_list_contacts(query="...", platform="wechat")`
   - `im_list_sessions(platform="wechat", limit=30)`
4. **对话上下文切片**：
   - `im_get_chat_history(talker="...", platform="wechat", limit=50)`
5. **按需即刻更新**：
   - `im_trigger_sync(platform="wechat", force=True)`

## 严格安全底线

- 绝对只读：不发送、不回复、不转发、不修改任何微信消息；
- 零出网：数据仅在本机存储与检索，不上传第三方。
