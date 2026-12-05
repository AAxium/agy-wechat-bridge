"""WeChat Bridge FastAPI 服务入口 (:8080)。"""

from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

import httpx
import uvicorn
from fastapi import FastAPI
from pydantic import BaseModel, Field

from bridge.state_manager import CommandAction, StateManager
from bridge.wechat_adapter import WeChatAdapter

ROOT_DIR = Path(__file__).resolve().parent.parent


def load_config() -> dict[str, Any]:
    env_path = os.getenv("AGY_WECHAT_CONFIG")
    candidates = [
        Path(env_path) if env_path else None,
        ROOT_DIR / "config.json",
        ROOT_DIR / "config.example.json",
    ]
    for path in candidates:
        if path and path.is_file():
            with path.open("r", encoding="utf-8") as f:
                return json.load(f)
    return {}


CONFIG = load_config()
BRIDGE_CFG = CONFIG.get("bridge", {})
CONNECTOR_CFG = CONFIG.get("connector", {})

LOG_LEVEL = str(CONFIG.get("log_level", "INFO")).upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("agy.bridge.main")

CONNECTOR_BASE_URL = (
    f"http://{CONNECTOR_CFG.get('host', '127.0.0.1')}:"
    f"{CONNECTOR_CFG.get('port', 9001)}"
)
HTTP_TIMEOUT = float(CONNECTOR_CFG.get("http_timeout_seconds", 10.0))

state_manager = StateManager(
    require_prefix_when_idle=bool(BRIDGE_CFG.get("require_prefix_when_idle", True)),
    idle_prefixes=BRIDGE_CFG.get("idle_prefixes"),
)

wechat_adapter = WeChatAdapter(
    target_wxid=str(BRIDGE_CFG.get("target_wxid", "filehelper")),
    allow_self_messages=bool(BRIDGE_CFG.get("allow_self_messages", True)),
    send_rate_limit_seconds=float(BRIDGE_CFG.get("send_rate_limit_seconds", 1.5)),
    max_message_length=int(BRIDGE_CFG.get("max_message_length", 1500)),
    mock_mode=bool(BRIDGE_CFG.get("mock_mode", False)),
)


def forward_to_connector(payload: dict[str, Any]) -> tuple[bool, str]:
    """将解析后的微信指令同步转发至 Agy Connector (:9001)。"""
    url = f"{CONNECTOR_BASE_URL}/api/wechat_command"
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT) as client:
            resp = client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            return True, json.dumps(data, ensure_ascii=False)
    except Exception as exc:
        logger.error("转发微信指令至 Connector (%s) 失败: %s", url, exc)
        return False, str(exc)


def handle_incoming_wechat_text(sender: str, content: str) -> dict[str, Any]:
    """统一处理来自 WeChatFerry 或模拟接口的微信文本消息。"""
    parsed = state_manager.parse_wechat_command(content)

    if parsed.action == CommandAction.IGNORE:
        logger.debug("忽略非触发消息: %s", content)
        return {"handled": False, "action": parsed.action.value}

    if parsed.action == CommandAction.QUERY_STATUS:
        wechat_adapter.enqueue_text(state_manager.format_status_message())
        return {"handled": True, "action": parsed.action.value}

    if parsed.action == CommandAction.HELP:
        wechat_adapter.enqueue_text(state_manager.format_help_message())
        return {"handled": True, "action": parsed.action.value}

    payload = parsed.to_payload(sender=sender)
    state_manager.record_reply(payload)

    ok, detail = forward_to_connector(payload)
    if ok:
        if parsed.selected_option:
            opt_label = parsed.selected_option.get("label", parsed.text)
            ack = f"🤖 [Agy] ✅ 已收到选择 [{parsed.selected_option.get('key')}] {opt_label}，正在转发给 Antigravity。"
        else:
            ack = f"🤖 [Agy] ✅ 指令已转发至 Antigravity：{parsed.text[:80]}"
        wechat_adapter.enqueue_text(ack)
    else:
        wechat_adapter.enqueue_text(
            "🤖 [Agy] ⚠️ 指令已暂存，但未能连接到 Antigravity Connector (:9001)。"
            "请确认 Antigravity MCP 插件已启动。"
        )

    return {
        "handled": True,
        "action": parsed.action.value,
        "forwarded": ok,
        "connector_response": detail,
        "payload": payload,
    }


wechat_adapter.set_message_handler(handle_incoming_wechat_text)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    wechat_adapter.start()
    logger.info(
        "WeChat Bridge 已就绪: http://%s:%s -> Connector: %s",
        BRIDGE_CFG.get("host", "127.0.0.1"),
        BRIDGE_CFG.get("port", 8080),
        CONNECTOR_BASE_URL,
    )
    try:
        yield
    finally:
        wechat_adapter.stop()


app = FastAPI(
    title="Antigravity WeChat Bridge",
    version="0.1.0",
    lifespan=lifespan,
)


class PushRequest(BaseModel):
    task_id: Optional[str] = Field(default=None, description="任务唯一 ID，留空则自动生成或沿用当前任务")
    title: str = Field(default="Antigravity 任务更新", description="推送标题")
    message: str = Field(..., description="正文内容或问题描述")
    status: str = Field(
        default="running",
        description="状态: running / waiting_input / completed / failed / cancelled",
    )
    options: Optional[list[Any]] = Field(
        default=None,
        description="可选的决策列表（字符串列表或 {key, label, value} 对象列表）",
    )


class SimulateWeChatRequest(BaseModel):
    text: str = Field(..., description="模拟用户在微信文件传输助手中发送的文本")
    sender: str = Field(default="filehelper", description="模拟发送者 wxid")


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "wechat-bridge",
        "mock_mode": wechat_adapter.mock_mode,
        "wechat_connected": wechat_adapter.is_connected,
        "target_wxid": wechat_adapter.target_wxid,
        "connector_url": CONNECTOR_BASE_URL,
        "current_task": (
            state_manager.get_current_task().to_dict()
            if state_manager.get_current_task()
            else None
        ),
    }


@app.post("/api/push")
def push_message(req: PushRequest) -> dict[str, Any]:
    record = state_manager.update_task(
        title=req.title,
        message=req.message,
        status=req.status,
        options=req.options,
        task_id=req.task_id,
    )
    formatted = state_manager.format_push_message(record)
    queued_chunks = wechat_adapter.enqueue_text(formatted)
    return {
        "ok": True,
        "task_id": record.task_id,
        "status": record.status.value,
        "queued_chunks": queued_chunks,
        "formatted_preview": formatted,
    }


@app.get("/api/state")
def get_state() -> dict[str, Any]:
    return state_manager.get_state_snapshot()


@app.get("/api/replies")
def drain_replies() -> dict[str, Any]:
    """供 Connector 异常重启后兜底拉取未消费的微信回复。"""
    replies = state_manager.drain_pending_replies()
    return {"count": len(replies), "replies": replies}


@app.post("/api/simulate_wechat")
def simulate_wechat(req: SimulateWeChatRequest) -> dict[str, Any]:
    """本地联调测试接口：模拟从文件传输助手收到一条微信消息。"""
    result = handle_incoming_wechat_text(req.sender, req.text)
    return {"ok": True, **result}


if __name__ == "__main__":
    host = str(BRIDGE_CFG.get("host", "127.0.0.1"))
    port = int(BRIDGE_CFG.get("port", 8080))
    uvicorn.run("bridge.main:app", host=host, port=port, reload=False)
