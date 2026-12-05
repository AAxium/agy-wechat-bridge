"""接入管理模块：多账号 Profile 切换、动态连接 / 断开、会话列表与会话切换。

同时提供配置文件读写工具（兼容源码运行与 PyInstaller 打包后的 exe 运行）。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

if TYPE_CHECKING:
    from bridge.wechat_adapter import WeChatAdapter

logger = logging.getLogger("agy.bridge.access")

FILEHELPER_WXID = "filehelper"
FILEHELPER_NAME = "文件传输助手"
MAX_RECENT_SESSIONS = 10

# 微信内置系统账号，不出现在会话列表中
SYSTEM_WXIDS = {
    "fmessage", "medianote", "floatbottle", "qmessage", "qqmail", "tmessage",
    "weixin", "newsapp", "notifymessage", "qqsync", "voip", "voipapp",
    "blogapp", "masssendapp", "feedsapp", "facebookapp", "weibo", "lbsapp",
    "shakeapp", "brandsessionholder", "officialaccounts", "helper_entry",
    "mphelper", "exmail_tool", "linkedinplugin", "cardpackage", "voicevoipapp",
    "voiceinputapp", "googlecontact", "qqfriend", "readerapp", "pc_share",
    "opencustomerservicemsg", "appbrand_notify_message", "downloaderapp",
    "gamelifehistory", "userexperience_alarm", "notification_messages",
}

SESSION_TYPE_ORDER = {"filehelper": 0, "room": 1, "friend": 2, "openim": 3, "official": 4}


# ----------------------------------------------------------------------
# 配置读写
# ----------------------------------------------------------------------
def get_app_root() -> Path:
    """可写的应用根目录：源码运行为项目根目录，打包后为 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_resource_root() -> Path:
    """只读资源目录：打包后为 PyInstaller 解包目录。"""
    base = getattr(sys, "_MEIPASS", None)
    return Path(base) if base else get_app_root()


def resolve_config_path() -> Path:
    env = os.getenv("AGY_WECHAT_CONFIG")
    return Path(env) if env else get_app_root() / "config.json"


def load_config() -> dict[str, Any]:
    candidates = [
        resolve_config_path(),
        get_app_root() / "config.example.json",
        get_resource_root() / "config.example.json",
    ]
    for path in candidates:
        if path.is_file():
            try:
                with path.open("r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as exc:
                logger.error("读取配置文件 %s 失败: %s", path, exc)
    return {}


def save_config(config: dict[str, Any], path: Optional[Path] = None) -> Path:
    target = Path(path) if path else resolve_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, target)
    return target


# ----------------------------------------------------------------------
# 数据模型
# ----------------------------------------------------------------------
class ConnectionState(str, Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    MOCK = "mock"
    ERROR = "error"


STATE_LABELS = {
    ConnectionState.DISCONNECTED: "未连接",
    ConnectionState.CONNECTING: "连接中…",
    ConnectionState.CONNECTED: "已连接",
    ConnectionState.MOCK: "Mock 模式",
    ConnectionState.ERROR: "连接失败",
}

ACTIVE_STATES = (ConnectionState.CONNECTED, ConnectionState.MOCK)


@dataclass
class AccountProfile:
    """一个微信账号接入预设。

    - wcf_host 为空：本机注入（WeChatFerry 自动注入当前登录的 PC 微信）
    - wcf_host 非空：连接远程 / 多开实例的 WeChatFerry RPC (host:port)
    """

    id: str
    name: str
    backend: str = "auto"  # auto / weixin4 / wcferry
    wcf_host: str = ""
    wcf_port: int = 10086
    target_wxid: str = FILEHELPER_WXID
    target_name: str = FILEHELPER_NAME
    mock_mode: bool = False
    block_until_login: bool = True
    note: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any], fallback_id: Optional[str] = None) -> "AccountProfile":
        pid = str(data.get("id") or fallback_id or f"profile-{uuid.uuid4().hex[:6]}").strip()
        try:
            port = int(data.get("wcf_port") or 10086)
        except (TypeError, ValueError):
            port = 10086
        target = str(data.get("target_wxid") or FILEHELPER_WXID).strip() or FILEHELPER_WXID
        backend = str(data.get("backend") or "auto").strip().lower()
        if backend not in ("auto", "weixin4", "wcferry"):
            backend = "auto"
        return cls(
            id=pid,
            name=str(data.get("name") or pid).strip() or pid,
            backend=backend,
            wcf_host=str(data.get("wcf_host") or "").strip(),
            wcf_port=port,
            target_wxid=target,
            target_name=str(data.get("target_name") or (FILEHELPER_NAME if target == FILEHELPER_WXID else "")).strip(),
            mock_mode=bool(data.get("mock_mode", False)),
            block_until_login=bool(data.get("block_until_login", True)),
            note=str(data.get("note") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def endpoint_label(self) -> str:
        if self.mock_mode:
            return "Mock 模拟"
        if self.backend == "weixin4":
            return "微信 4.x (UI Automation)"
        if self.wcf_host:
            return f"RPC {self.wcf_host}:{self.wcf_port}"
        if self.backend == "auto":
            return "自动检测 (4.x UIA / 3.9 注入)"
        return f"本机注入 :{self.wcf_port}"


def classify_session(wxid: str) -> str:
    if wxid == FILEHELPER_WXID:
        return "filehelper"
    if wxid.endswith("@chatroom"):
        return "room"
    if wxid.startswith("gh_"):
        return "official"
    if wxid.endswith("@openim"):
        return "openim"
    return "friend"


# ----------------------------------------------------------------------
# 接入管理器
# ----------------------------------------------------------------------
class AccessManager:
    """线程安全的接入管理器，统一管理账号 Profile、连接状态与当前会话。"""

    def __init__(
        self,
        adapter: "WeChatAdapter",
        config: dict[str, Any],
        config_path: Optional[Path] = None,
    ) -> None:
        self._adapter = adapter
        self._config = config
        self._config_path = Path(config_path) if config_path else resolve_config_path()
        self._lock = threading.RLock()
        self._connect_lock = threading.Lock()
        self._listeners_lock = threading.Lock()
        self._listeners: list[Callable[[str, dict[str, Any]], None]] = []

        self._profiles: dict[str, AccountProfile] = {}
        self._load_profiles()
        active = str(config.get("active_profile") or "")
        self._active_id = active if active in self._profiles else next(iter(self._profiles))

        self._state = ConnectionState.DISCONNECTED
        self._last_error = ""
        self._last_message = ""
        self._connected_at: Optional[float] = None

        self._sessions_cache: list[dict[str, Any]] = []
        self._sessions_loaded_at = 0.0
        self._recent: list[dict[str, str]] = []
        for item in config.get("recent_sessions") or []:
            if isinstance(item, dict) and item.get("wxid"):
                self._recent.append(
                    {
                        "wxid": str(item["wxid"]),
                        "name": str(item.get("name") or item["wxid"]),
                        "type": classify_session(str(item["wxid"])),
                    }
                )
        del self._recent[MAX_RECENT_SESSIONS:]

        self._adapter.set_target_wxid(self._active_profile().target_wxid)
        self._adapter.add_event_listener(self._on_adapter_event)

    # ------------------------------------------------------------------
    # 基础
    # ------------------------------------------------------------------
    @property
    def adapter(self) -> "WeChatAdapter":
        return self._adapter

    @property
    def config(self) -> dict[str, Any]:
        return self._config

    @property
    def state(self) -> ConnectionState:
        return self._state

    def _load_profiles(self) -> None:
        bridge_cfg = self._config.get("bridge", {}) or {}
        for idx, item in enumerate(self._config.get("profiles") or []):
            if isinstance(item, dict):
                profile = AccountProfile.from_dict(item, fallback_id=f"profile-{idx + 1}")
                self._profiles[profile.id] = profile
        if not self._profiles:
            target = str(bridge_cfg.get("target_wxid") or FILEHELPER_WXID)
            default = AccountProfile(
                id="default",
                name="本机微信（默认）",
                target_wxid=target,
                target_name=FILEHELPER_NAME if target == FILEHELPER_WXID else "",
                mock_mode=bool(bridge_cfg.get("mock_mode", False)),
            )
            self._profiles[default.id] = default

    def _active_profile(self) -> AccountProfile:
        return self._profiles[self._active_id]

    def add_listener(self, listener: Callable[[str, dict[str, Any]], None]) -> None:
        with self._listeners_lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[str, dict[str, Any]], None]) -> None:
        with self._listeners_lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def emit(self, event: str, data: Optional[dict[str, Any]] = None) -> None:
        with self._listeners_lock:
            listeners = list(self._listeners)
        payload = data or {}
        for listener in listeners:
            try:
                listener(event, payload)
            except Exception:
                logger.exception("AccessManager 监听器执行失败 (event=%s)", event)

    def _emit_status(self) -> None:
        self.emit("status", self.status())

    def _on_adapter_event(self, event: str, data: dict[str, Any]) -> None:
        if event == "state":
            with self._lock:
                if data.get("mode") == "offline" and self._state in ACTIVE_STATES:
                    self._state = ConnectionState.DISCONNECTED
                    self._connected_at = None
            self.emit("adapter_state", data)
            self._emit_status()
            return
        self.emit(event, data)

    def _persist_locked(self) -> None:
        self._config["profiles"] = [p.to_dict() for p in self._profiles.values()]
        self._config["active_profile"] = self._active_id
        self._config["recent_sessions"] = list(self._recent)
        try:
            save_config(self._config, self._config_path)
        except Exception as exc:
            logger.warning("保存配置文件 %s 失败: %s", self._config_path, exc)

    def _lookup_name(self, wxid: str) -> str:
        if wxid == FILEHELPER_WXID:
            return FILEHELPER_NAME
        for s in self._sessions_cache:
            if s["wxid"] == wxid:
                return s["display"]
        for r in self._recent:
            if r["wxid"] == wxid:
                return r["name"]
        profile = self._active_profile()
        if profile.target_wxid == wxid and profile.target_name:
            return profile.target_name
        return wxid

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._lock:
            profile = self._active_profile()
            target = self._adapter.target_wxid
            info = self._adapter.self_info
            return {
                "state": self._state.value,
                "state_label": STATE_LABELS[self._state],
                "mode": self._adapter.mode,
                "active_profile": profile.id,
                "profile": profile.to_dict(),
                "endpoint": profile.endpoint_label(),
                "target_wxid": target,
                "target_name": self._lookup_name(target),
                "self_wxid": self._adapter.self_wxid,
                "self_name": info.get("name", ""),
                "last_error": self._last_error,
                "last_message": self._last_message,
                "connected_at": self._connected_at,
                "auto_connect": self.auto_connect,
                "recent_sessions": list(self._recent),
            }

    def profiles_payload(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_profile": self._active_id,
                "profiles": [p.to_dict() for p in self._profiles.values()],
            }

    # ------------------------------------------------------------------
    # 连接 / 断开
    # ------------------------------------------------------------------
    def connect(self, profile_id: Optional[str] = None) -> dict[str, Any]:
        """同步连接（阻塞直到成功 / 失败）。并发调用时抛出 RuntimeError。"""
        if not self._connect_lock.acquire(blocking=False):
            raise RuntimeError("正在连接中，请稍候…")
        try:
            with self._lock:
                if profile_id and profile_id != self._active_id:
                    if profile_id not in self._profiles:
                        raise ValueError(f"未找到账号配置: {profile_id}")
                    self._active_id = profile_id
                    self._sessions_cache = []
                    self._persist_locked()
                profile = self._active_profile()
                self._state = ConnectionState.CONNECTING
                self._last_error = ""
                self._last_message = f"正在连接 {profile.name}（{profile.endpoint_label()}）…"
            self._emit_status()

            self._adapter.set_target_wxid(profile.target_wxid)
            ok, message = self._adapter.connect(
                wcf_host=profile.wcf_host or None,
                wcf_port=profile.wcf_port,
                mock_mode=profile.mock_mode,
                block_until_login=profile.block_until_login,
                backend=profile.backend,
            )
            with self._lock:
                if ok:
                    self._state = ConnectionState.MOCK if self._adapter.mock_mode else ConnectionState.CONNECTED
                    self._connected_at = time.time()
                    self._last_message = message
                    self._last_error = ""
                    self._sessions_cache = []
                else:
                    self._state = ConnectionState.ERROR
                    self._connected_at = None
                    self._last_error = message
            self._emit_status()
            return self.status()
        finally:
            self._connect_lock.release()

    def connect_async(self, profile_id: Optional[str] = None) -> threading.Thread:
        def _run() -> None:
            try:
                self.connect(profile_id)
            except Exception as exc:
                logger.warning("后台连接失败: %s", exc)

        thread = threading.Thread(target=_run, name="wechat-auto-connect", daemon=True)
        thread.start()
        return thread

    def disconnect(self) -> dict[str, Any]:
        self._adapter.disconnect()
        with self._lock:
            self._state = ConnectionState.DISCONNECTED
            self._connected_at = None
            self._last_message = "已断开连接"
        self._emit_status()
        return self.status()

    # ------------------------------------------------------------------
    # Profile 管理
    # ------------------------------------------------------------------
    def switch_profile(self, profile_id: str, reconnect: Optional[bool] = None) -> dict[str, Any]:
        """切换账号。reconnect=None 时：若切换前处于连接状态则自动重连新账号。"""
        with self._lock:
            if profile_id not in self._profiles:
                raise ValueError(f"未找到账号配置: {profile_id}")
            if self._state == ConnectionState.CONNECTING:
                raise RuntimeError("正在连接中，请稍后再切换账号")
            was_active = self._state in ACTIVE_STATES
            if profile_id == self._active_id and reconnect is not True:
                return self.status()

        should_reconnect = was_active if reconnect is None else bool(reconnect)
        if was_active:
            self.disconnect()

        with self._lock:
            self._active_id = profile_id
            profile = self._active_profile()
            self._sessions_cache = []
            self._state = ConnectionState.DISCONNECTED
            self._last_error = ""
            self._last_message = f"已切换到账号: {profile.name}"
            self._persist_locked()
        self._adapter.set_target_wxid(profile.target_wxid)
        logger.info("已切换账号 Profile: %s (%s)", profile.name, profile.id)
        self.emit("profiles_changed", self.profiles_payload())
        self._emit_status()

        if should_reconnect:
            return self.connect()
        return self.status()

    def upsert_profile(self, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            pid = str(data.get("id") or "").strip()
            existing = self._profiles.get(pid) if pid else None
            merged: dict[str, Any] = existing.to_dict() if existing else {}
            merged.update({k: v for k, v in data.items() if v is not None})
            if not pid:
                merged["id"] = f"profile-{uuid.uuid4().hex[:6]}"
            profile = AccountProfile.from_dict(merged)
            self._profiles[profile.id] = profile
            is_active = profile.id == self._active_id
            self._persist_locked()
        if is_active:
            self._adapter.set_target_wxid(profile.target_wxid)
        logger.info("已保存账号 Profile: %s (%s)", profile.name, profile.id)
        self.emit("profiles_changed", self.profiles_payload())
        self._emit_status()
        return profile.to_dict()

    def delete_profile(self, profile_id: str) -> dict[str, Any]:
        with self._lock:
            if profile_id not in self._profiles:
                raise ValueError(f"未找到账号配置: {profile_id}")
            if len(self._profiles) <= 1:
                raise ValueError("至少需要保留一个账号配置")
            was_active = profile_id == self._active_id
            if was_active and self._state in (*ACTIVE_STATES, ConnectionState.CONNECTING):
                raise ValueError("请先断开当前账号的连接，再删除该配置")
            del self._profiles[profile_id]
            if was_active:
                self._active_id = next(iter(self._profiles))
                self._sessions_cache = []
            new_target = self._active_profile().target_wxid
            self._persist_locked()
        if was_active:
            self._adapter.set_target_wxid(new_target)
        self.emit("profiles_changed", self.profiles_payload())
        self._emit_status()
        return self.profiles_payload()

    # ------------------------------------------------------------------
    # 会话
    # ------------------------------------------------------------------
    @staticmethod
    def _filehelper_session() -> dict[str, Any]:
        return {
            "wxid": FILEHELPER_WXID,
            "name": FILEHELPER_NAME,
            "remark": "",
            "display": FILEHELPER_NAME,
            "type": "filehelper",
        }

    def _build_sessions(self, contacts: list[dict[str, str]]) -> list[dict[str, Any]]:
        seen = {FILEHELPER_WXID}
        sessions: list[dict[str, Any]] = [self._filehelper_session()]
        for c in contacts:
            wxid = c.get("wxid", "")
            if not wxid or wxid in seen or wxid in SYSTEM_WXIDS:
                continue
            seen.add(wxid)
            name = c.get("name", "")
            remark = c.get("remark", "")
            sessions.append(
                {
                    "wxid": wxid,
                    "name": name,
                    "remark": remark,
                    "display": remark or name or wxid,
                    "type": classify_session(wxid),
                }
            )
        sessions.sort(key=lambda s: (SESSION_TYPE_ORDER.get(s["type"], 9), s["display"].lower()))
        return sessions

    def list_sessions(
        self,
        refresh: bool = False,
        keyword: str = "",
        include_official: bool = False,
        session_type: str = "",
    ) -> list[dict[str, Any]]:
        if refresh or not self._sessions_cache:
            contacts = self._adapter.get_contacts()
            sessions = self._build_sessions(contacts)
            with self._lock:
                self._sessions_cache = sessions
                self._sessions_loaded_at = time.time()
            self.emit("sessions_refreshed", {"count": len(sessions)})

        with self._lock:
            sessions = list(self._sessions_cache) or [self._filehelper_session()]

        kw = (keyword or "").strip().lower()
        result = []
        for s in sessions:
            if s["type"] == "official" and not include_official:
                continue
            if session_type and s["type"] != session_type and s["type"] != "filehelper":
                continue
            if kw and kw not in s["display"].lower() and kw not in s["name"].lower() and kw not in s["wxid"].lower():
                continue
            result.append(s)
        return result

    def switch_session(self, wxid: str, name: str = "") -> dict[str, Any]:
        value = (wxid or "").strip()
        if not value:
            raise ValueError("会话 wxid 不能为空")
        with self._lock:
            display = (name or "").strip() or self._lookup_name(value)
        self._adapter.set_target_wxid(value)
        with self._lock:
            profile = self._active_profile()
            profile.target_wxid = value
            profile.target_name = display
            self._recent = [r for r in self._recent if r["wxid"] != value]
            self._recent.insert(0, {"wxid": value, "name": display, "type": classify_session(value)})
            del self._recent[MAX_RECENT_SESSIONS:]
            self._persist_locked()
        logger.info("当前会话已切换为: %s (%s)", display, value)
        self.emit("session_changed", {"wxid": value, "name": display, "profile_id": profile.id})
        self._emit_status()
        return self.status()

    # ------------------------------------------------------------------
    # 应用设置
    # ------------------------------------------------------------------
    @property
    def auto_connect(self) -> bool:
        return bool((self._config.get("bridge") or {}).get("auto_connect", False))

    def set_auto_connect(self, enabled: bool) -> None:
        with self._lock:
            self._config.setdefault("bridge", {})["auto_connect"] = bool(enabled)
            self._persist_locked()

    def get_app_settings(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._config.get("app") or {})

    def update_app_settings(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            self._config.setdefault("app", {}).update(kwargs)
            self._persist_locked()
            return dict(self._config["app"])
