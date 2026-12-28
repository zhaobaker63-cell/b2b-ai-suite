---
name: dingtalk-query
description: "钉钉本地数据只读检索指南。安全检索钉钉历史消息（含群聊）、定位钉盘与聊天文件、查询组织成员通讯录与最近会话、执行按需增量更新。"
---

# dingtalk-query

钉钉本地数据只读感知指南。数据来自本机钉钉数据库（AES-128-ECB 页解密 + 128 分片消息 + 统一仓库 + FTS5 全文索引）。

## 核心工具

1. **全文检索**：
   - `im_search_messages(query="...", platform="dingtalk", limit=30)`，返回发言人、时间、正文与高亮片段。
2. **本地文件定位**：
   - `im_find_media(query="...", platform="dingtalk", kind="file", limit=20)`，返回钉盘缓存（DingpanSync）与聊天文件的真实绝对路径。
3. **通讯录与会话**：
   - `im_list_contacts(query="...", platform="dingtalk")`，查询组织成员姓名与 UID。
   - `im_list_sessions(platform="dingtalk", limit=30)`，会话 ID 为钉钉 cid。
4. **对话上下文切片**：
   - `im_get_chat_history(talker="<cid>", platform="dingtalk", limit=50)`，按时间正序返回。
5. **按需即刻更新**：
   - `im_trigger_sync(platform="dingtalk", force=True)`

## 使用要点

- 钉钉消息正文可能来自 JSON（text / markdown / attachments），工具已自动归一化为可读文本。
- 会话 ID（cid）先从 `im_list_sessions` 获取，再查历史。

## 严格安全底线

- 绝对只读：不发送、不回复、不转发、不修改任何钉钉消息；
- 零出网：数据仅在本机存储与检索，不上传第三方。
