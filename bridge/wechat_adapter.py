"""WeChatFerry 封装模块。

- 运行时 connect / disconnect（支持本机注入或远程 RPC host:port，以及 Mock 模式）
- 获取联系人列表（用于会话切换）
- 动态切换监听 / 发送目标 target_wxid
- 限流分片发送队列 + 回环消息过滤
- 事件监听器（供接入管理与桌面 UI 订阅）
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

logger = logging.getLogger("agy.bridge.wechat")

BOT_PREFIX = "🤖 [Agy]"

MODE_OFFLINE = "offline"
MODE_WECHAT = "wechat"
MODE_WEIXIN4 = "weixin4"
MODE_MOCK = "mock"

MOCK_SELF_WXID = "wxid_mock_self"

MOCK_CONTACTS: list[dict[str, str]] = [
    {"wxid": "filehelper", "name": "文件传输助手", "remark": "", "code": ""},
    {"wxid": "wxid_mock_alice", "name": "Alice (Mock)", "remark": "测试好友 A", "code": "alice"},
    {"wxid": "wxid_mock_bob", "name": "Bob (Mock)", "remark": "", "code": "bob"},
    {"wxid": "10001@chatroom", "name": "Agy 测试群 (Mock)", "remark": "", "code": ""},
    {"wxid": "gh_mock_official", "name": "某公众号 (Mock)", "remark": "", "code": ""},
]

EventListener = Callable[[str, dict[str, Any]], None]


def env_force_mock() -> bool:
    return os.getenv("WECHAT_MOCK_MODE", "").strip().lower() in {"1", "true", "yes"}


class WeChatAdapter:
    """对 wcferry 的线程安全封装。"""

    def __init__(
        self,
        target_wxid: str = "filehelper",
        allow_self_messages: bool = True,
        send_rate_limit_seconds: float = 1.5,
        max_message_length: int = 1500,
        mock_mode: bool = False,
        allowed_senders: Optional[list[str]] = None,
        on_message: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.allow_self_messages = allow_self_messages
        self.allowed_senders = {s.strip() for s in (allowed_senders or []) if s and s.strip()}
        self.send_rate_limit_seconds = max(0.2, float(send_rate_limit_seconds))
        self.max_message_length = max(200, int(max_message_length))
        self._default_mock = bool(mock_mode)
        self._on_message = on_message

        self._target_lock = threading.Lock()
        self._target_wxid = (target_wxid or "filehelper").strip() or "filehelper"

        # 连接相关
        self._conn_lock = threading.RLock()
        self._rpc_lock = threading.Lock()
        self._wcf: Any = None
        self._weixin4: Any = None
        self._mode: str = MODE_OFFLINE
        self._self_wxid: Optional[str] = None
        self._self_info: dict[str, Any] = {}
        self._connected_at: Optional[float] = None
        self._listen_stop = threading.Event()
        self._listener_thread: Optional[threading.Thread] = None

        # 发送队列
        self._stop_event = threading.Event()
        self._send_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._sender_thread: Optional[threading.Thread] = None
        self._last_send_ts: float = 0.0

        # 回环过滤
        self._sent_lock = threading.Lock()
        self._recent_sent: deque[tuple[str, float]] = deque(maxlen=100)

        # 事件监听
        self._listeners_lock = threading.Lock()
        self._listeners: list[EventListener] = []

    # ------------------------------------------------------------------
    # 属性
    # ------------------------------------------------------------------
    @property
    def target_wxid(self) -> str:
        with self._target_lock:
            return self._target_wxid

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def is_connected(self) -> bool:
        """是否已真实连接 PC 微信（3.9 wcferry 或 4.x UIA；Mock 模式不算）。"""
        return self._mode in (MODE_WECHAT, MODE_WEIXIN4)

    @property
    def mock_mode(self) -> bool:
        return self._mode == MODE_MOCK

    @property
    def is_ready(self) -> bool:
        return self._mode in (MODE_WECHAT, MODE_WEIXIN4, MODE_MOCK)

    @property
    def self_wxid(self) -> Optional[str]:
        return self._self_wxid

    @property
    def self_info(self) -> dict[str, Any]:
        return dict(self._self_info)

    def describe(self) -> dict[str, Any]:
        return {
            "mode": self._mode,
            "connected": self.is_connected,
            "mock_mode": self.mock_mode,
            "self_wxid": self._self_wxid,
            "self_name": self._self_info.get("name", ""),
            "target_wxid": self.target_wxid,
            "connected_at": self._connected_at,
        }

    # ------------------------------------------------------------------
    # 事件 / 回调
    # ------------------------------------------------------------------
    def set_message_handler(self, handler: Callable[[str, str], None]) -> None:
        self._on_message = handler

    def add_event_listener(self, listener: EventListener) -> None:
        with self._listeners_lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_event_listener(self, listener: EventListener) -> None:
        with self._listeners_lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        with self._listeners_lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(event, data)
            except Exception:
                logger.exception("WeChatAdapter 事件监听器执行失败 (event=%s)", event)

    def set_target_wxid(self, wxid: str) -> None:
        value = (wxid or "").strip()
        if not value:
            raise ValueError("target_wxid 不能为空")
        with self._target_lock:
            changed = value != self._target_wxid
            self._target_wxid = value
        if changed:
            logger.info("监听 / 推送目标会话已切换为: %s", value)
            if self._mode == MODE_WEIXIN4 and self._weixin4 is not None:
                try:
                    self._weixin4.reset_baseline()
                    self._weixin4.ensure_session_open(value)
                except Exception as exc:
                    logger.warning("微信 4.x 切换会话窗口失败: %s", exc)
            self._emit("target_changed", {"target_wxid": value})

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self, auto_connect: bool = False) -> None:
        """启动发送队列线程；auto_connect=True 时立即按默认参数连接。"""
        self._stop_event.clear()
        if self._sender_thread is None or not self._sender_thread.is_alive():
            self._sender_thread = threading.Thread(
                target=self._sender_loop, name="wechat-sender", daemon=True
            )
            self._sender_thread.start()
        if auto_connect:
            self.connect()

    def stop(self) -> None:
        """停止发送线程并断开微信连接（可重复调用）。"""
        self._stop_event.set()
        self.disconnect()
        logger.info("WeChatAdapter 已停止。")

    def connect(
        self,
        wcf_host: Optional[str] = None,
        wcf_port: int = 10086,
        mock_mode: Optional[bool] = None,
        block_until_login: bool = True,
        backend: str = "auto",
    ) -> tuple[bool, str]:
        """连接 PC 微信。返回 (是否成功, 说明文本)。已连接时会先断开再重连。

        backend 可选:
        - "auto": 有 wcf_host 时用 wcferry；否则若运行 WeChat.exe 用 wcferry，运行 Weixin.exe 用 weixin4
        - "weixin4": 强制使用微信 4.x UI Automation 驱动
        - "wcferry": 强制使用微信 3.9.x WeChatFerry 驱动
        """
        use_mock = env_force_mock() or self._default_mock or bool(mock_mode) or backend == "mock"
        ok = False
        message = ""

        with self._conn_lock:
            self._disconnect_locked()

            if use_mock:
                self._mode = MODE_MOCK
                self._self_wxid = MOCK_SELF_WXID
                self._self_info = {"wxid": MOCK_SELF_WXID, "name": "Mock 用户"}
                self._connected_at = time.time()
                ok, message = True, "已进入 Mock 模式（未连接 PC 微信，消息仅打印到日志）"
            else:
                chosen = (backend or "auto").strip().lower()
                if chosen == "auto":
                    if wcf_host:
                        chosen = "wcferry"
                    else:
                        has_3, has_4 = self._detect_local_wechat_versions()
                        if has_3:
                            chosen = "wcferry"
                        elif has_4:
                            chosen = "weixin4"
                        else:
                            ok = False
                            message = (
                                "未检测到正在运行的 PC 微信（Weixin.exe 4.x 或 WeChat.exe 3.9.x）。"
                                "请先打开并登录电脑版微信，或切换至「Mock 联调」账号。"
                            )
                            chosen = ""

                if chosen == "weixin4":
                    ok, message = self._connect_weixin4_locked()
                elif chosen == "wcferry":
                    ok, message = self._connect_wcf_locked(wcf_host, wcf_port, block_until_login)

        logger.info(message) if ok else logger.error(message)
        self._emit("state", self.describe())
        return ok, message

    @staticmethod
    def _detect_local_wechat_versions() -> tuple[bool, bool]:
        """返回 (has_wechat_3_9, has_weixin_4_x)。"""
        if os.name != "nt":
            return False, False
        import subprocess

        try:
            out = subprocess.check_output(
                ["tasklist", "/NH", "/FO", "CSV"],
                text=True,
                encoding="mbcs",
                errors="ignore",
                timeout=3.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).lower()
        except Exception:
            return False, False
        return ('"wechat.exe"' in out, '"weixin.exe"' in out)

    def _connect_weixin4_locked(self) -> tuple[bool, str]:
        from bridge.weixin4_driver import Weixin4Driver

        driver = Weixin4Driver()
        ok, message = driver.connect()
        if not ok:
            self._mode = MODE_OFFLINE
            return False, message

        self._weixin4 = driver
        self._self_wxid = "weixin4_local"
        self._self_info = {"wxid": "weixin4_local", "name": "微信 4.x (UIA)"}
        self._mode = MODE_WEIXIN4
        self._connected_at = time.time()

        # 尝试切换到当前目标会话（例如文件传输助手）
        try:
            driver.ensure_session_open(self.target_wxid)
        except Exception as exc:
            logger.warning("微信 4.x 打开默认会话失败: %s", exc)

        self._listen_stop = threading.Event()
        self._listener_thread = threading.Thread(
            target=self._weixin4_listener_loop,
            args=(driver, self._listen_stop),
            name="weixin4-listener",
            daemon=True,
        )
        self._listener_thread.start()
        return True, message

    @staticmethod
    def _check_local_wechat_process() -> Optional[str]:
        """检查本机是否运行了 wcferry 支持的 WeChat.exe (3.9.x)，避免触发 wcferry os._exit(1)。"""
        import subprocess

        try:
            out = subprocess.check_output(
                ["tasklist", "/NH", "/FO", "CSV"],
                text=True,
                encoding="mbcs",
                errors="ignore",
                timeout=3.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).lower()
        except Exception:
            return None

        has_wechat_3 = '"wechat.exe"' in out
        has_weixin_4 = '"weixin.exe"' in out
        if not has_wechat_3:
            if has_weixin_4:
                return (
                    "检测到本机运行的是微信 4.x（Weixin.exe），但 wcferry 仅支持 PC 微信 3.9.x（WeChat.exe）。"
                    "请安装并登录微信 3.9.x，或切换至「Mock 联调」账号测试。"
                )
            return (
                "未检测到正在运行的 PC 微信 3.9.x（WeChat.exe）。"
                "请先启动并登录 PC 微信 3.9.x，或切换至「Mock 联调」账号测试。"
            )
        return None

    def _connect_wcf_locked(
        self,
        wcf_host: Optional[str],
        wcf_port: int,
        block_until_login: bool,
    ) -> tuple[bool, str]:
        try:
            from wcferry import Wcf  # type: ignore
        except ImportError as exc:
            return False, f"未安装 wcferry（pip install wcferry），或改用 Mock 账号联调: {exc}"

        # 本机注入前置检查：wcferry 在找不到 WeChat.exe 3.9.x 时会调用 os._exit(1) 导致桌面端闪退
        if not wcf_host and os.name == "nt":
            preflight_err = self._check_local_wechat_process()
            if preflight_err:
                self._mode = MODE_OFFLINE
                return False, preflight_err

        kwargs: dict[str, Any] = {
            "port": int(wcf_port or 10086),
            "debug": False,
            "block": bool(block_until_login),
        }
        if wcf_host:
            kwargs["host"] = wcf_host

        endpoint = f"{wcf_host}:{kwargs['port']}" if wcf_host else f"本机注入 :{kwargs['port']}"
        logger.info("正在连接 PC 微信 (%s)...", endpoint)

        wcf = None
        try:
            wcf = Wcf(**kwargs)
            if not wcf.is_login():
                raise RuntimeError("PC 微信尚未登录，请先在电脑端扫码登录后重试")
            self_wxid = wcf.get_self_wxid()
            try:
                info = dict(wcf.get_user_info() or {})
            except Exception:
                info = {}
            info.setdefault("wxid", self_wxid)
            wcf.enable_receiving_msg()
        except (Exception, SystemExit) as exc:
            if wcf is not None:
                try:
                    wcf.cleanup()
                except Exception:
                    pass
            self._mode = MODE_OFFLINE
            if isinstance(exc, SystemExit):
                return (
                    False,
                    f"连接 PC 微信失败 ({endpoint}): wcferry 初始化退出 (code={exc.code})。"
                    "请确认本机已安装并登录与 wcferry 匹配的 PC 微信 3.9.x（当前 wcferry 不支持微信 4.x Weixin.exe）。",
                )
            return False, f"连接 PC 微信失败 ({endpoint}): {exc}"

        self._wcf = wcf
        self._self_wxid = self_wxid
        self._self_info = info
        self._mode = MODE_WECHAT
        self._connected_at = time.time()

        self._listen_stop = threading.Event()
        self._listener_thread = threading.Thread(
            target=self._listener_loop,
            args=(wcf, self._listen_stop),
            name="wechat-listener",
            daemon=True,
        )
        self._listener_thread.start()
        name = info.get("name") or self_wxid
        return True, f"已连接 PC 微信: {name} ({self_wxid}) via {endpoint}"

    def disconnect(self) -> None:
        with self._conn_lock:
            was_ready = self._mode != MODE_OFFLINE
            self._disconnect_locked()
        if was_ready:
            logger.info("已断开 PC 微信连接。")
            self._emit("state", self.describe())

    def _disconnect_locked(self) -> None:
        self._listen_stop.set()
        wcf, self._wcf = self._wcf, None
        if wcf is not None:
            try:
                wcf.disable_recv_msg()
            except Exception:
                pass
            try:
                wcf.cleanup()
            except Exception:
                pass
        weixin4, self._weixin4 = self._weixin4, None
        if weixin4 is not None:
            try:
                weixin4.disconnect()
            except Exception:
                pass
        thread = self._listener_thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        self._listener_thread = None
        self._mode = MODE_OFFLINE
        self._self_wxid = None
        self._self_info = {}
        self._connected_at = None

    # ------------------------------------------------------------------
    # 联系人
    # ------------------------------------------------------------------
    def get_contacts(self) -> list[dict[str, str]]:
        """返回联系人列表 [{wxid, name, remark, code}]。未连接时返回空列表。"""
        mode = self._mode
        if mode == MODE_MOCK:
            return [dict(c) for c in MOCK_CONTACTS]
        if mode == MODE_WEIXIN4 and self._weixin4 is not None:
            return self._weixin4.get_sessions()
        wcf = self._wcf
        if mode != MODE_WECHAT or wcf is None:
            return []
        with self._rpc_lock:
            raw = wcf.get_contacts() or []
        result: list[dict[str, str]] = []
        for c in raw:
            wxid = str(c.get("wxid") or "").strip()
            if not wxid:
                continue
            result.append(
                {
                    "wxid": wxid,
                    "name": str(c.get("name") or ""),
                    "remark": str(c.get("remark") or ""),
                    "code": str(c.get("code") or ""),
                }
            )
        return result

    # ------------------------------------------------------------------
    # 发送
    # ------------------------------------------------------------------
    def enqueue_text(self, text: str, receiver: Optional[str] = None) -> int:
        """将文本分片后加入限流发送队列，返回入队分片数。"""
        target = receiver or self.target_wxid
        chunks = self._split_message(text, self.max_message_length)
        for chunk in chunks:
            self._send_queue.put((target, chunk))
        return len(chunks)

    @staticmethod
    def _split_message(text: str, max_len: int) -> list[str]:
        content = (text or "").strip()
        if not content:
            return []
        if len(content) <= max_len:
            return [content]

        chunks: list[str] = []
        current_lines: list[str] = []
        current_len = 0
        for line in content.splitlines():
            if len(line) > max_len:
                if current_lines:
                    chunks.append("\n".join(current_lines))
                    current_lines, current_len = [], 0
                for i in range(0, len(line), max_len):
                    chunks.append(line[i : i + max_len])
                continue
            added = len(line) + (1 if current_lines else 0)
            if current_len + added > max_len:
                chunks.append("\n".join(current_lines))
                current_lines, current_len = [line], len(line)
            else:
                current_lines.append(line)
                current_len += added
        if current_lines:
            chunks.append("\n".join(current_lines))
        return chunks

    def _record_sent(self, content: str) -> None:
        with self._sent_lock:
            self._recent_sent.append((content.strip(), time.time()))

    def _is_echo_message(self, content: str) -> bool:
        stripped = content.strip()
        if stripped.startswith(BOT_PREFIX):
            return True
        now = time.time()
        with self._sent_lock:
            return any(now - ts <= 60.0 and txt == stripped for txt, ts in self._recent_sent)

    def _sender_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                receiver, content = self._send_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                elapsed = time.time() - self._last_send_ts
                if elapsed < self.send_rate_limit_seconds:
                    if self._stop_event.wait(self.send_rate_limit_seconds - elapsed):
                        break

                self._record_sent(content)
                wcf = self._wcf
                weixin4 = self._weixin4
                delivered = False
                if self._mode == MODE_WECHAT and wcf is not None:
                    with self._rpc_lock:
                        ret = wcf.send_text(content, receiver)
                    if ret != 0:
                        logger.warning("微信发送返回 ret=%s，1 秒后重试一次", ret)
                        time.sleep(1.0)
                        with self._rpc_lock:
                            ret = wcf.send_text(content, receiver)
                    delivered = ret == 0
                    logger.info("已发送微信消息至 %s (%d 字符, ret=%s)", receiver, len(content), ret)
                elif self._mode == MODE_WEIXIN4 and weixin4 is not None:
                    delivered = weixin4.send_text(content, receiver)
                    if not delivered:
                        logger.warning("微信 4.x 发送失败，1 秒后重试一次")
                        time.sleep(1.0)
                        delivered = weixin4.send_text(content, receiver)
                    logger.info(
                        "已通过微信 4.x (UIA) 发送消息至 %s (%d 字符, ok=%s)",
                        receiver,
                        len(content),
                        delivered,
                    )
                else:
                    tag = "MOCK SEND" if self._mode == MODE_MOCK else "OFFLINE (未连接微信)"
                    logger.info("[%s -> %s]\n%s", tag, receiver, content)
                self._last_send_ts = time.time()
                self._emit(
                    "message_sent",
                    {
                        "receiver": receiver,
                        "content": content,
                        "delivered": delivered,
                        "mode": self._mode,
                        "timestamp": self._last_send_ts,
                    },
                )
            except Exception as exc:
                logger.exception("发送微信消息异常: %s", exc)
            finally:
                self._send_queue.task_done()

    # ------------------------------------------------------------------
    # 监听
    # ------------------------------------------------------------------
    def _is_target_message(self, msg: Any) -> bool:
        if getattr(msg, "type", None) != 1:  # 仅文本
            return False

        target = self.target_wxid
        sender = getattr(msg, "sender", "") or ""
        roomid = getattr(msg, "roomid", "") or ""
        if sender != target and roomid != target:
            return False

        is_self = False
        if hasattr(msg, "from_self") and callable(msg.from_self):
            try:
                is_self = bool(msg.from_self())
            except Exception:
                is_self = False
        if is_self and not self.allow_self_messages:
            return False

        # 群聊目标：默认仅接受自己发出的或白名单成员的消息，防止群成员误触发
        if target.endswith("@chatroom") and not is_self and sender not in self.allowed_senders:
            return False
        return True

    def _listener_loop(self, wcf: Any, stop: threading.Event) -> None:
        logger.info("WeChatFerry 消息监听线程已启动。")
        while not stop.is_set() and not self._stop_event.is_set():
            try:
                msg = wcf.get_msg(block=True)
            except queue.Empty:
                continue
            except Exception as exc:
                if stop.is_set():
                    break
                logger.warning("读取微信消息异常: %s", exc)
                time.sleep(1.0)
                continue

            if msg is None or not self._is_target_message(msg):
                continue
            content = (getattr(msg, "content", "") or "").strip()
            if not content or self._is_echo_message(content):
                continue

            sender = getattr(msg, "sender", "") or self.target_wxid
            logger.info("收到微信消息 [%s]: %s", sender, content)
            self._emit(
                "message_received",
                {"sender": sender, "content": content, "timestamp": time.time()},
            )
            if self._on_message:
                try:
                    self._on_message(sender, content)
                except Exception as exc:
                    logger.exception("处理微信消息回调失败: %s", exc)
        logger.info("WeChatFerry 消息监听线程已退出。")

    def _weixin4_listener_loop(self, driver: Any, stop: threading.Event) -> None:
        logger.info("微信 4.x (UIA) 消息轮询线程已启动。")
        while not stop.is_set() and not self._stop_event.is_set():
            try:
                new_msgs = driver.poll_new_messages()
            except Exception as exc:
                if stop.is_set():
                    break
                logger.warning("微信 4.x 轮询消息异常: %s", exc)
                stop.wait(1.5)
                continue

            sender = self.target_wxid
            for content in new_msgs:
                stripped = (content or "").strip()
                if not stripped or self._is_echo_message(stripped):
                    continue
                logger.info("收到微信 4.x 消息 [%s]: %s", sender, stripped)
                self._emit(
                    "message_received",
                    {"sender": sender, "content": stripped, "timestamp": time.time()},
                )
                if self._on_message:
                    try:
                        self._on_message(sender, stripped)
                    except Exception as exc:
                        logger.exception("处理微信 4.x 消息回调失败: %s", exc)

            stop.wait(driver.poll_interval_seconds)
        logger.info("微信 4.x (UIA) 消息轮询线程已退出。")
