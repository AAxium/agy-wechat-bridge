"""WeChatFerry 封装模块：负责 PC 微信消息监听与限流队列发送。"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from collections import deque
from typing import Callable, Optional

logger = logging.getLogger("agy.bridge.wechat")

BOT_PREFIX = "🤖 [Agy]"


class WeChatAdapter:
    """对 wcferry 的线程安全封装，内置限流发送队列与回环防重机制。"""

    def __init__(
        self,
        target_wxid: str = "filehelper",
        allow_self_messages: bool = True,
        send_rate_limit_seconds: float = 1.5,
        max_message_length: int = 1500,
        mock_mode: bool = False,
        on_message: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.target_wxid = target_wxid
        self.allow_self_messages = allow_self_messages
        self.send_rate_limit_seconds = max(0.2, float(send_rate_limit_seconds))
        self.max_message_length = max(200, int(max_message_length))
        self.mock_mode = mock_mode or os.getenv("WECHAT_MOCK_MODE", "").lower() in {
            "1",
            "true",
            "yes",
        }
        self._on_message = on_message

        self._wcf = None
        self._self_wxid: Optional[str] = None
        self._connected: bool = False
        self._stop_event = threading.Event()
        self._send_queue: queue.Queue[tuple[str, str]] = queue.Queue()

        # 记录近期由本程序发出的文本，防止文件传输助手自发自收造成回环
        self._sent_lock = threading.Lock()
        self._recent_sent: deque[tuple[str, float]] = deque(maxlen=100)
        self._last_send_ts: float = 0.0

        self._sender_thread: Optional[threading.Thread] = None
        self._listener_thread: Optional[threading.Thread] = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def self_wxid(self) -> Optional[str]:
        return self._self_wxid

    def set_message_handler(self, handler: Callable[[str, str], None]) -> None:
        self._on_message = handler

    def start(self) -> None:
        """启动发送队列线程；非 Mock 模式下连接 WeChatFerry 并启动监听线程。"""
        self._stop_event.clear()

        self._sender_thread = threading.Thread(
            target=self._sender_loop,
            name="wechat-sender",
            daemon=True,
        )
        self._sender_thread.start()

        if self.mock_mode:
            self._connected = False
            logger.warning(
                "WeChatAdapter 运行在 MOCK 模式（不连接 PC 微信，仅打印发送日志）。"
            )
            return

        try:
            from wcferry import Wcf  # type: ignore
        except ImportError as exc:
            logger.error(
                "未安装 wcferry，请执行 pip install wcferry 或设置 WECHAT_MOCK_MODE=1 进行联调: %s",
                exc,
            )
            self.mock_mode = True
            return

        try:
            self._wcf = Wcf(debug=False)
            self._self_wxid = self._wcf.get_self_wxid()
            self._wcf.enable_receiving_msg()
            self._connected = True
            logger.info(
                "WeChatFerry 已连接，当前微信 wxid=%s，监听目标=%s",
                self._self_wxid,
                self.target_wxid,
            )
        except Exception as exc:
            logger.exception("连接 PC 微信失败，将降级为未连接状态: %s", exc)
            self._connected = False
            return

        self._listener_thread = threading.Thread(
            target=self._listener_loop,
            name="wechat-listener",
            daemon=True,
        )
        self._listener_thread.start()

    def stop(self) -> None:
        """优雅关闭监听、发送线程及 WeChatFerry 连接。"""
        self._stop_event.set()
        if self._wcf is not None:
            try:
                self._wcf.disable_recv_msg()
            except Exception:
                pass
            try:
                self._wcf.cleanup()
            except Exception:
                pass
            self._wcf = None
        self._connected = False
        logger.info("WeChatAdapter 已停止。")

    def enqueue_text(self, text: str, receiver: Optional[str] = None) -> int:
        """将文本按长度分片并加入限流发送队列，返回入队分片数。"""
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
                    current_lines = []
                    current_len = 0
                for i in range(0, len(line), max_len):
                    chunks.append(line[i : i + max_len])
                continue

            added = len(line) + (1 if current_lines else 0)
            if current_len + added > max_len:
                chunks.append("\n".join(current_lines))
                current_lines = [line]
                current_len = len(line)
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
            for sent_text, ts in self._recent_sent:
                if now - ts <= 60.0 and sent_text == stripped:
                    return True
        return False

    def _sender_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                receiver, content = self._send_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            try:
                elapsed = time.time() - self._last_send_ts
                if elapsed < self.send_rate_limit_seconds:
                    wait_sec = self.send_rate_limit_seconds - elapsed
                    if self._stop_event.wait(wait_sec):
                        break

                self._record_sent(content)
                if self.mock_mode or not self._connected or self._wcf is None:
                    logger.info("[MOCK SEND -> %s]\n%s", receiver, content)
                else:
                    ret = self._wcf.send_text(content, receiver)
                    if ret != 0:
                        logger.warning(
                            "微信发送返回非零状态码 ret=%s，1 秒后重试一次", ret
                        )
                        time.sleep(1.0)
                        self._wcf.send_text(content, receiver)
                    else:
                        logger.info(
                            "已发送微信消息至 %s (%d 字符)", receiver, len(content)
                        )
                self._last_send_ts = time.time()
            except Exception as exc:
                logger.exception("发送微信消息异常: %s", exc)
            finally:
                self._send_queue.task_done()

    def _is_target_message(self, msg) -> bool:
        """判断消息是否来自监听目标（默认文件传输助手）。"""
        # 仅处理文本消息 (type == 1)
        if getattr(msg, "type", None) != 1:
            return False

        sender = getattr(msg, "sender", "") or ""
        roomid = getattr(msg, "roomid", "") or ""

        if self.target_wxid == "filehelper":
            if sender != "filehelper" and roomid != "filehelper":
                return False
        else:
            if sender != self.target_wxid and roomid != self.target_wxid:
                return False

        is_self = False
        if hasattr(msg, "from_self") and callable(msg.from_self):
            is_self = bool(msg.from_self())
        if is_self and not self.allow_self_messages:
            return False

        return True

    def _listener_loop(self) -> None:
        logger.info("WeChatFerry 消息监听线程已启动。")
        while not self._stop_event.is_set():
            if self._wcf is None:
                break
            try:
                msg = self._wcf.get_msg(block=True)
            except queue.Empty:
                continue
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                logger.warning("读取微信消息异常: %s", exc)
                time.sleep(1.0)
                continue

            if msg is None:
                continue

            if not self._is_target_message(msg):
                continue

            content = (getattr(msg, "content", "") or "").strip()
            if not content:
                continue

            if self._is_echo_message(content):
                logger.debug("忽略程序自身发出的回环消息。")
                continue

            sender = getattr(msg, "sender", "") or self.target_wxid
            logger.info("收到微信消息 [%s]: %s", sender, content)
            if self._on_message:
                try:
                    self._on_message(sender, content)
                except Exception as exc:
                    logger.exception("处理微信消息回调失败: %s", exc)
