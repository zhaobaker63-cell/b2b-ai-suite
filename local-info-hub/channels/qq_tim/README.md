# QQ/TIM 通道 (qq_tim)

Windows QQ/TIM 本地数据库只读解析。

- **数据源**：`Tencent Files/<uin>/Msg3.0index.db`（优先）、`Msg3.0.db`（回退）、`FileRecv` / `Image` / `Video`
- **机制**：XXTEA(btea) 8192B 页解密；密钥来自 DPAPI 缓存 `tim_keys.enc`，可用 `key_capture.py`（Frida hook，需 `requirements-keycapture.txt`）重新捕获
- **平台标识**：`platform="qq"`

目录说明：

- `provider.py` — `QQProvider`
- `crypto.py` — `xxtea_decrypt_page` / `decrypt_tim_sqlite`
- `parser.py` — `Msg3.0.db` 二进制 TLV 文本解码
- `key_capture.py` — 可选：TIM 登录时捕获数据库密钥
- `tests/test_qq.py` — 渠道单测
