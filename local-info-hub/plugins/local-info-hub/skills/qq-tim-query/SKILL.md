---
name: qq-tim-query
description: "QQ/TIM 本地数据只读检索指南。安全检索 QQ/TIM 历史消息、定位接收文件（FileRecv）、查询会话与联系人、执行按需增量更新。"
---

# qq-tim-query

QQ/TIM 本地数据只读感知指南。数据来自本机 QQ/TIM 数据库（XXTEA 页解密 Msg3.0index.db / Msg3.0.db + 统一仓库 + FTS5 全文索引）。

## 核心工具

1. **全文检索**：
   - `im_search_messages(query="...", platform="qq", limit=30)`，返回发言人、时间、正文与高亮片段。
2. **本地文件定位**：
   - `im_find_media(query="...", platform="qq", kind="file", limit=20)`，返回 FileRecv / Image / Video 中的真实绝对路径。
3. **通讯录与会话**：
   - `im_list_contacts(query="...", platform="qq")`
   - `im_list_sessions(platform="qq", limit=30)`，会话 ID 为 QQ 号或群号。
4. **对话上下文切片**：
   - `im_get_chat_history(talker="<QQ号或群号>", platform="qq", limit=50)`
5. **按需即刻更新**：
   - `im_trigger_sync(platform="qq", force=True)`

## 严格安全底线

- 绝对只读：不发送、不回复、不转发、不修改任何 QQ/TIM 消息；
- 零出网：数据仅在本机存储与检索，不上传第三方。
