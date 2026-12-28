"""
轻量级本地结构化可观测性模块（JSONL 格式）。
单文件追加写入，不启动任何外部服务或网络端口。
仅记录性能、时延、阶段和错误码，绝不记录客户名、产品名称、金额或SQL等业务敏感数据。
"""
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

# 动态定位日志输出路径
_ROOT = next(p for p in Path(__file__).resolve().parents if (p / "AGENTS.md").is_file())
_LOG_DIR = _ROOT / "private" / "analysis" / "telemetry"

try:
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass


def emit(event: str, instance_id: str = "default", request_id: str = "", tool: str = "",
         phase: str = "execute", duration_ms: float = 0.0, lock_wait_ms: float = 0.0,
         row_count: int = 0, outcome: str = "OK", code: str = ""):
    """写入一条脱敏的结构化事件记录"""
    if os.environ.get("CRM_TELEMETRY", "1") == "0":
        return
        
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    log_file = _LOG_DIR / f"{stamp}.jsonl"
    
    record = {
        "ts": time.time(),
        "time": datetime.now(timezone.utc).isoformat(),
        "instance": instance_id or "default",
        "req_id": request_id or "",
        "event": event,
        "phase": phase,
        "tool": tool,
        "dur_ms": round(duration_ms, 2),
        "wait_ms": round(lock_wait_ms, 2),
        "rows": row_count,
        "outcome": outcome,
        "code": code
    }
    
    try:
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass
