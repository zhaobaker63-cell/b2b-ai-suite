# 部署与接入指南

1. 准备外部数据目录（不在本仓库内）：放置只读 CRM SQLite 快照、产品 RAG 生成库、产品图片目录与离线模型权重。
2. 复制 `config/gateway.example.json` 的环境变量配置到服务器运行环境（务必设置强随机 `GATEWAY_HMAC_SALT`，保持 `GATEWAY_ALLOW_LOOPBACK_ADMIN=false`、`GATEWAY_MEDIA_REQUIRE_AUTH=true`）。
3. 使用 `python -B gateway/server/manage_keys.py` 为各部门签发独立密钥（仅在服务端存 HMAC-SHA256 哈希）。
4. 启动网关：`python -B gateway/server/gateway_server.py`（默认监听 `127.0.0.1:8765`，内网/Tailscale 组网时设为私网接口）。
5. 业务同事电脑运行 `python -B gateway/client/bind_department_key.py` 完成一次性绑定，并配置 `config/mcp.example.json` 接入 Agent。
6. 邮箱、微信、QQ/TIM、钉钉聊天记录请在各自电脑通过 `local-info-hub` 本地只读挂载，不经过本网关。
