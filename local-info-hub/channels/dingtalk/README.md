# 钉钉通道 (dingtalk)

Windows 钉钉本地数据库只读解析。

- **数据源**：`DingTalkFiles/<uid>_v2|v3/DBFiles`（`dingtalk.db` 含 128 个 `tbmsg_*` 分片、`members.db` 含 `tbmember_*`、`DingpanSync` 等）
- **机制**：`MD5(uid)[:16]` 派生密钥 → AES-128-ECB 4096B 页解密到临时文件 → 只读解析后删除临时文件
- **平台标识**：`platform="dingtalk"`

目录说明：

- `provider.py` — `DingTalkProvider`
- `crypto.py` — `DingTalkDecryptor`（密钥派生 + 页解密）
- `parser.py` — 钉钉消息 JSON / contentType 归一化
- `tests/test_dingtalk.py` — 渠道单测（含加解密回环）
