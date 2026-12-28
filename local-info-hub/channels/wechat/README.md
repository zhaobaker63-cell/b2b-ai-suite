# 微信通道 (wechat)

Windows 微信 4.x 本地加密数据库只读解析。

- **数据源**：`xwechat_files/<account>/db_storage`（`message_*.db` 分片、`contact.db`、`session.db`、`hardlink.db`）
- **机制**：进程内存扫描提取 SQLCipher 密钥（HMAC 校验）→ DPAPI 缓存；`immutable=1` 零锁只读；zstd 解压消息体
- **平台标识**：`platform="wechat"`（`im_*` 工具）或 `wechat_*` 兼容别名

目录说明：

- `provider.py` — `WeChatProvider`（实现 `hub.base.BaseChannelProvider`）
- `core/` — 进程/目录探测 `detector.py`、密钥扫描 `key_scanner.py`、只读连接 `reader.py`、异常 `errors.py`
- `parser/` — 消息解析 `msg_parser.py`、附件映射 `media_matcher.py`
- `tests/test_wechat.py` — 渠道单测
