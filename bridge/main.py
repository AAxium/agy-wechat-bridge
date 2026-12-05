"""WeChat Bridge FastAPI 服务入口 (:8080)。

- 独立运行：``python -m bridge.main``
- 嵌入运行：桌面客户端 (app.py) 通过 :class:`BridgeServer` 在后台线程拉起

对 Agy Connector 的 HTTP 协议（/api/push、/health、POST :9001/api/wechat_command）保持完全兼容。
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from contextlib import asynccontextmanager
from typing import Any, Optional

import httpx
import uvicorn
from fastapi import Body, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from bridge.access_manager import AccessManager, load_config
from bridge.state_manager import CommandAction, StateManager
from bridge.wechat_adapter import WeChatAdapter

CONFIG = load_config()
BRIDGE_CFG = CONFIG.setdefault("bridge", {})
CONNECTOR_CFG = CONFIG.get("connector", {}) or {}

LOG_LEVEL = str(CONFIG.get("log_level", "INFO")).upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("agy.bridge.main")

BRIDGE_HOST = str(BRIDGE_CFG.get("host", "127.0.0.1"))
BRIDGE_PORT = int(BRIDGE_CFG.get("port", 8080))
CONNECTOR_BASE_URL = (
    f"http://{CONNECTOR_CFG.get('host', '127.0.0.1')}:{CONNECTOR_CFG.get('port', 9001)}"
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
    allowed_senders=BRIDGE_CFG.get("allowed_senders") or [],
)

access_manager = AccessManager(wechat_adapter, CONFIG)

# 命令行独立运行 (python -m bridge.main / start_bridge.bat) 时保持旧版行为：启动即连接微信
_STANDALONE_AUTO_CONNECT = False


# ----------------------------------------------------------------------
# 微信指令处理
# ----------------------------------------------------------------------
def forward_to_connector(payload: dict[str, Any]) -> tuple[bool, str]:
    """将解析后的微信指令同步转发至 Agy Connector (:9001)。"""
    url = f"{CONNECTOR_BASE_URL}/api/wechat_command"
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT) as client:
            resp = client.post(url, json=payload)
            resp.raise_for_status()
            return True, json.dumps(resp.json(), ensure_ascii=False)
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
            opt = parsed.selected_option
            ack = f"🤖 [Agy] ✅ 已收到选择 [{opt.get('key')}] {opt.get('label', parsed.text)}，正在转发给 Antigravity。"
        else:
            ack = f"🤖 [Agy] ✅ 指令已转发至 Antigravity：{parsed.text[:80]}"
        wechat_adapter.enqueue_text(ack)
    else:
        wechat_adapter.enqueue_text(
            "🤖 [Agy] ⚠️ 指令已暂存，但未能连接到 Antigravity Connector (:9001)。"
            "请确认 Antigravity MCP 插件已启动。"
        )

    access_manager.emit(
        "wechat_command",
        {
            "action": parsed.action.value,
            "text": parsed.text,
            "task_id": parsed.task_id,
            "sender": sender,
            "forwarded": ok,
        },
    )
    return {
        "handled": True,
        "action": parsed.action.value,
        "forwarded": ok,
        "connector_response": detail,
        "payload": payload,
    }


wechat_adapter.set_message_handler(handle_incoming_wechat_text)


# ----------------------------------------------------------------------
# FastAPI
# ----------------------------------------------------------------------
@asynccontextmanager
async def lifespan(_app: FastAPI):
    wechat_adapter.start()
    if access_manager.auto_connect or _STANDALONE_AUTO_CONNECT:
        logger.info("auto_connect 已开启，正在后台连接微信…")
        access_manager.connect_async()
    logger.info(
        "WeChat Bridge 已就绪: http://%s:%s -> Connector: %s",
        BRIDGE_HOST,
        BRIDGE_PORT,
        CONNECTOR_BASE_URL,
    )
    try:
        yield
    finally:
        wechat_adapter.stop()


app = FastAPI(title="Antigravity WeChat Bridge", version="0.2.0", lifespan=lifespan)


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
    text: str = Field(..., description="模拟用户在微信中发送的文本")
    sender: str = Field(default="filehelper", description="模拟发送者 wxid")


class ConnectRequest(BaseModel):
    profile_id: Optional[str] = Field(default=None, description="要连接的账号 Profile ID，留空使用当前账号")
    wait: bool = Field(default=True, description="是否同步等待连接结果")


class SwitchProfileRequest(BaseModel):
    profile_id: str
    reconnect: Optional[bool] = Field(default=None, description="留空：切换前已连接则自动重连")


class SwitchSessionRequest(BaseModel):
    wxid: str
    name: str = ""


@app.get("/health")
def health() -> dict[str, Any]:
    task = state_manager.get_current_task()
    return {
        "status": "ok",
        "service": "wechat-bridge",
        "mock_mode": wechat_adapter.mock_mode,
        "wechat_connected": wechat_adapter.is_connected,
        "connection_state": access_manager.state.value,
        "active_profile": access_manager.status()["active_profile"],
        "target_wxid": wechat_adapter.target_wxid,
        "connector_url": CONNECTOR_BASE_URL,
        "current_task": task.to_dict() if task else None,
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
    access_manager.emit(
        "task_push",
        {
            "task_id": record.task_id,
            "title": record.title,
            "status": record.status.value,
            "message": record.message,
            "options": [o.label for o in record.options],
        },
    )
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
    """本地联调测试接口：模拟从当前会话收到一条微信消息。"""
    return {"ok": True, **handle_incoming_wechat_text(req.sender, req.text)}


# ---------------- 接入管理 API ----------------
@app.get("/api/access/status")
def access_status() -> dict[str, Any]:
    return access_manager.status()


@app.get("/api/access/profiles")
def access_profiles() -> dict[str, Any]:
    return access_manager.profiles_payload()


@app.post("/api/access/profiles")
def access_upsert_profile(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        return {"ok": True, "profile": access_manager.upsert_profile(payload)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/access/profiles/{profile_id}")
def access_delete_profile(profile_id: str) -> dict[str, Any]:
    try:
        return {"ok": True, **access_manager.delete_profile(profile_id)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/access/profile/switch")
def access_switch_profile(req: SwitchProfileRequest) -> dict[str, Any]:
    try:
        return access_manager.switch_profile(req.profile_id, reconnect=req.reconnect)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/access/connect")
def access_connect(req: Optional[ConnectRequest] = None) -> dict[str, Any]:
    req = req or ConnectRequest()
    if not req.wait:
        access_manager.connect_async(req.profile_id)
        return {"ok": True, "async": True, **access_manager.status()}
    try:
        return access_manager.connect(req.profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/access/disconnect")
def access_disconnect() -> dict[str, Any]:
    return access_manager.disconnect()


@app.get("/api/access/sessions")
def access_sessions(
    refresh: bool = Query(default=False),
    keyword: str = Query(default=""),
    include_official: bool = Query(default=False),
    session_type: str = Query(default="", description="filehelper / friend / room / official"),
) -> dict[str, Any]:
    try:
        sessions = access_manager.list_sessions(
            refresh=refresh,
            keyword=keyword,
            include_official=include_official,
            session_type=session_type,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"获取联系人失败: {exc}") from exc
    return {
        "count": len(sessions),
        "target_wxid": wechat_adapter.target_wxid,
        "sessions": sessions,
    }


@app.post("/api/access/session")
def access_switch_session(req: SwitchSessionRequest) -> dict[str, Any]:
    try:
        return access_manager.switch_session(req.wxid, req.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ----------------------------------------------------------------------
# 后台线程运行（供桌面客户端拉起）
# ----------------------------------------------------------------------
class _ThreadedUvicornServer(uvicorn.Server):
    """在子线程运行 uvicorn 时禁止注册信号处理器。"""

    def install_signal_handlers(self) -> None:  # noqa: D401
        return


def is_port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


class BridgeServer:
    """在后台线程中启动 / 停止 Bridge HTTP 服务。"""

    def __init__(self, host: Optional[str] = None, port: Optional[int] = None) -> None:
        self.host = host or BRIDGE_HOST
        self.port = int(port or BRIDGE_PORT)
        self._lock = threading.Lock()
        self._server: Optional[_ThreadedUvicornServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def is_running(self) -> bool:
        return bool(
            self._thread is not None
            and self._thread.is_alive()
            and self._server is not None
            and self._server.started
        )

    def start(self, timeout: float = 15.0) -> tuple[bool, str]:
        with self._lock:
            if self.is_running:
                return True, f"Bridge 服务已在运行: {self.url}"
            if is_port_in_use(self.host, self.port):
                return False, (
                    f"端口 {self.port} 已被占用（可能已有 start_bridge.bat 实例在运行），"
                    "请先关闭占用进程后点击「重启 Bridge」。"
                )
            config = uvicorn.Config(
                app,
                host=self.host,
                port=self.port,
                log_config=None,
                access_log=False,
                lifespan="on",
            )
            server = _ThreadedUvicornServer(config)
            thread = threading.Thread(target=server.run, name="wechat-bridge-http", daemon=True)
            self._server, self._thread = server, thread
            thread.start()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if server.started:
                return True, f"Bridge 服务已启动: {self.url}"
            if not thread.is_alive():
                return False, "Bridge 服务启动失败，详见运行日志。"
            time.sleep(0.05)
        return False, "Bridge 服务启动超时。"

    def stop(self, timeout: float = 8.0) -> None:
        with self._lock:
            server, thread = self._server, self._thread
        if server is None:
            return
        server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        with self._lock:
            self._server = None
            self._thread = None
        logger.info("Bridge 服务已停止。")


if __name__ == "__main__":
    _STANDALONE_AUTO_CONNECT = True
    uvicorn.run(app, host=BRIDGE_HOST, port=BRIDGE_PORT)
