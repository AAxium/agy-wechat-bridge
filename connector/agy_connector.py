"""Agy Connector：FastMCP (stdio) 工具集 + 本地回调服务 (:9001) + Windows UI 注入。

注意：MCP stdio 模式使用 stdout 传输 JSON-RPC 帧，本模块所有日志（含 uvicorn）
均强制输出至 stderr，避免污染 MCP 通信协议。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

import httpx
import uvicorn
from fastapi import FastAPI
try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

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
UI_CFG = CONNECTOR_CFG.get("ui_inject", {})

LOG_LEVEL = str(CONFIG.get("log_level", "INFO")).upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("agy.connector")

BRIDGE_BASE_URL = (
    f"http://{BRIDGE_CFG.get('host', '127.0.0.1')}:"
    f"{BRIDGE_CFG.get('port', 8080)}"
)
CONNECTOR_HOST = str(CONNECTOR_CFG.get("host", "127.0.0.1"))
CONNECTOR_PORT = int(CONNECTOR_CFG.get("port", 9001))
HTTP_TIMEOUT = float(CONNECTOR_CFG.get("http_timeout_seconds", 10.0))


class CommandInbox:
    """线程安全的微信指令收件箱，支持 MCP 工具阻塞等待与非阻塞轮询。"""

    def __init__(self, max_items: int = 100) -> None:
        self._cond = threading.Condition()
        self._items: deque[dict[str, Any]] = deque(maxlen=max_items)
        self._active_waiters: int = 0

    @property
    def active_waiters(self) -> int:
        with self._cond:
            return self._active_waiters

    def size(self) -> int:
        with self._cond:
            return len(self._items)

    def push(self, command: dict[str, Any]) -> bool:
        """写入新指令并唤醒等待线程，返回当前是否存在活跃等待者。"""
        with self._cond:
            self._items.append(command)
            has_waiter = self._active_waiters > 0
            self._cond.notify_all()
            return has_waiter

    def drain(self, consume: bool = True) -> list[dict[str, Any]]:
        with self._cond:
            items = list(self._items)
            if consume:
                self._items.clear()
            return items

    def wait_for_command(
        self,
        task_id: str = "",
        timeout_seconds: float = 300.0,
    ) -> Optional[dict[str, Any]]:
        """阻塞等待一条匹配的微信指令，超时返回 None。"""
        deadline = time.monotonic() + max(1.0, float(timeout_seconds))
        target_task = task_id.strip()

        with self._cond:
            self._active_waiters += 1
            try:
                while True:
                    matched_idx = self._find_match_locked(target_task)
                    if matched_idx is not None:
                        item = self._items[matched_idx]
                        del self._items[matched_idx]
                        return item

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._cond.wait(timeout=remaining)
            finally:
                self._active_waiters -= 1

    def _find_match_locked(self, target_task: str) -> Optional[int]:
        if not self._items:
            return None
        if not target_task:
            return 0
        for idx, item in enumerate(self._items):
            item_task = str(item.get("task_id") or "")
            if not item_task or item_task == target_task:
                return idx
        return None


def _enable_dpi_awareness() -> None:
    """启用 Per-Monitor V2 DPI 感知，确保 Win32/UIA 坐标在任意缩放与多屏下一致。"""
    if os.name != "nt":
        return
    try:
        import ctypes

        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            import ctypes

            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _get_dpi_scale(hwnd: int) -> float:
    """获取指定窗口所在显示器的 DPI 缩放比例（1.0 / 1.25 / 1.5 / 2.0 等）。"""
    try:
        import ctypes

        dpi = ctypes.windll.user32.GetDpiForWindow(hwnd)
        if dpi and dpi > 0:
            return float(dpi) / 96.0
    except Exception:
        pass
    return 1.0


def _click_physical(x: int, y: int) -> None:
    """使用 Win32 物理坐标点击（兼容多显示器负坐标与任意 DPI 缩放）。"""
    import ctypes

    user32 = ctypes.windll.user32
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
    time.sleep(0.03)
    user32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP


class WindowsUIInjector:
    """将微信发来的异步指令通过 DPI 自适应 UIA / 坐标点击 + 剪贴板注入 Antigravity 聊天输入框。"""

    def __init__(self, cfg: dict[str, Any]) -> None:
        _enable_dpi_awareness()
        self.enabled = bool(cfg.get("enabled", True))
        self.only_when_no_waiter = bool(cfg.get("only_when_no_waiter", True))
        self.process_names: list[str] = [
            p.lower() for p in cfg.get("process_names", ["antigravity.exe"])
        ]
        self.window_title_keywords: list[str] = list(
            cfg.get("window_title_keywords", ["Antigravity", "Visual Studio Code"])
        )
        # 兜底点击的逻辑像素基准偏移（96 DPI 下的 DIP 值，运行时自动乘以显示器 DPI 缩放）
        self.click_bottom_dip: int = int(cfg.get("click_bottom_dip", 82))
        self.focus_chat_hotkey: list[str] = list(cfg.get("focus_chat_hotkey", []))
        self.submit_key: str = str(cfg.get("submit_key", "enter")).lower()
        self.focus_delay = float(cfg.get("focus_delay_seconds", 0.3))
        self.paste_delay = float(cfg.get("paste_delay_seconds", 0.25))
        self._lock = threading.Lock()

    def _find_target_hwnd(self) -> tuple[Optional[int], str]:
        """直接通过 Win32 QueryFullProcessImageNameW 按进程名精准查找 Antigravity 主窗口。"""
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

        by_pid: list[tuple[int, int, str]] = []
        by_title: list[tuple[int, int, str]] = []

        def _get_exe_name(pid: int) -> str:
            hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not hproc:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(512)
                size = wintypes.DWORD(512)
                if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                    return os.path.basename(buf.value).lower()
                return ""
            finally:
                kernel32.CloseHandle(hproc)

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(hwnd: int, _lp: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            title_buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, title_buf, 256)
            title = title_buf.value.strip()
            if not title:
                return True
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w = max(0, rect.right - rect.left)
            h = max(0, rect.bottom - rect.top)
            if w < 300 or h < 200:
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe_name = _get_exe_name(pid.value)
            if exe_name in self.process_names:
                by_pid.append((w * h, hwnd, title))
            elif any(kw.lower() in title.lower() for kw in self.window_title_keywords):
                if "agy wechat bridge" not in title.lower():
                    by_title.append((w * h, hwnd, title))
            return True

        user32.EnumWindows(_cb, 0)
        if by_pid:
            by_pid.sort(reverse=True)
            return by_pid[0][1], by_pid[0][2]
        if by_title:
            by_title.sort(reverse=True)
            return by_title[0][1], by_title[0][2]
        return None, ""

    @staticmethod
    def _activate_hwnd(hwnd: int) -> tuple[int, int, int, int]:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.2)

        fg = user32.GetForegroundWindow()
        if fg != hwnd:
            cur_tid = kernel32.GetCurrentThreadId()
            fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
            attached = False
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
            try:
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                if attached:
                    user32.AttachThreadInput(fg_tid, cur_tid, False)

        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        return rect.left, rect.top, rect.right, rect.bottom

    def inject(self, text: str) -> tuple[bool, str]:
        if not self.enabled:
            return False, "ui_inject disabled"
        content = (text or "").strip()
        if not content:
            return False, "empty text"

        with self._lock:
            try:
                import pyautogui  # type: ignore
                import pyperclip  # type: ignore
            except ImportError as exc:
                msg = f"缺少 UI 注入依赖 (pyautogui/pyperclip): {exc}"
                logger.warning(msg)
                return False, msg

            hwnd, title = self._find_target_hwnd()
            if not hwnd:
                msg = f"未找到 Antigravity 窗口 (processes={self.process_names})"
                logger.warning(msg)
                return False, msg

            previous_clipboard: Optional[str] = None
            try:
                previous_clipboard = pyperclip.paste()
            except Exception:
                previous_clipboard = None

            try:
                left, top, right, bottom = self._activate_hwnd(hwnd)
                time.sleep(self.focus_delay)
                w = max(1, right - left)
                h = max(1, bottom - top)
                dpi_scale = _get_dpi_scale(hwnd)

                focused_by_uia = False
                focus_method = "fallback_coord"
                try:
                    import uiautomation as auto  # type: ignore

                    with auto.UIAutomationInitializerInThread():
                        win = auto.ControlFromHandle(hwnd)
                        if win is not None and win.Exists(0.6):
                            # 遍历 UIA 树，按关键字 + 位置打分定位底部聊天输入框（完全与分辨率/缩放无关）
                            edits: list[tuple[int, int, int, Any]] = []
                            stack: list[tuple[Any, int]] = [(win, 0)]
                            visited = 0
                            min_edit_w = max(120, int(w * 0.20))
                            min_edit_h = max(14, int(14 * dpi_scale))
                            while stack and visited < 1500:
                                ctrl, depth = stack.pop()
                                visited += 1
                                try:
                                    ct = ctrl.ControlTypeName
                                    nm = (ctrl.Name or "").lower()
                                    aid = (ctrl.AutomationId or "").lower()
                                    if ct in ("EditControl", "DocumentControl"):
                                        r = ctrl.BoundingRectangle
                                        ew = r.right - r.left
                                        eh = r.bottom - r.top
                                        cx = (r.left + r.right) // 2
                                        cy = (r.top + r.bottom) // 2
                                        in_window = (
                                            left <= cx <= right and top <= cy <= bottom
                                        )
                                        if in_window and ew >= min_edit_w and eh >= min_edit_h:
                                            kw_hit = any(
                                                k in nm or k in aid
                                                for k in (
                                                    "描述任务",
                                                    "提出问题",
                                                    "ask",
                                                    "message",
                                                    "prompt",
                                                    "chat",
                                                    "composer",
                                                    "输入",
                                                )
                                            )
                                            # 排除顶部搜索框（位于窗口上半部分且含 search/搜索）
                                            is_search = (
                                                "search" in nm or "搜索" in nm
                                            ) and cy < top + h * 0.35
                                            if not is_search:
                                                in_bottom_half = 1 if cy > top + h * 0.5 else 0
                                                score = (
                                                    (200000 if kw_hit else 0)
                                                    + (50000 if in_bottom_half else 0)
                                                    + cy
                                                )
                                                edits.append((score, cx, cy, ctrl))
                                    if depth < 18:
                                        for ch in reversed(ctrl.GetChildren()):
                                            stack.append((ch, depth + 1))
                                except Exception:
                                    continue
                            if edits:
                                edits.sort(key=lambda x: x[0], reverse=True)
                                _score, cx, cy, target_edit = edits[0]
                                try:
                                    target_edit.SetFocus()
                                except Exception:
                                    pass
                                _click_physical(cx, cy)
                                time.sleep(0.15)
                                focused_by_uia = True
                                focus_method = f"uia({cx},{cy})"
                except Exception as exc:
                    logger.debug("UIA 定位 Antigravity 输入框失败，降级为 DPI 比例坐标点击: %s", exc)

                if not focused_by_uia:
                    scaled_offset = int(round(self.click_bottom_dip * dpi_scale))
                    # 按窗口高度做安全夹紧，兼容任意小窗/半屏/4K 全屏
                    scaled_offset = max(int(h * 0.08), min(scaled_offset, int(h * 0.22)))
                    click_x = int(left + w * 0.55)
                    click_y = int(bottom - scaled_offset)
                    _click_physical(click_x, click_y)
                    time.sleep(0.15)
                    focus_method = f"dpi_coord({click_x},{click_y},scale={dpi_scale:.2f})"
                    if self.focus_chat_hotkey:
                        pyautogui.hotkey(*self.focus_chat_hotkey)
                        time.sleep(0.15)

                pyperclip.copy(content)
                time.sleep(0.05)
                pyautogui.hotkey("ctrl", "v")
                time.sleep(self.paste_delay)

                if self.submit_key == "ctrl+enter":
                    pyautogui.hotkey("ctrl", "enter")
                elif self.submit_key == "enter":
                    pyautogui.press("enter")

                logger.info(
                    "已将微信指令注入窗口 [%s] via %s: %s",
                    title,
                    focus_method,
                    content[:80],
                )
                return True, f"injected into {title} via {focus_method}"
            except Exception as exc:
                msg = f"UI 注入执行异常: {exc}"
                logger.exception(msg)
                return False, msg
            finally:
                if previous_clipboard is not None:
                    try:
                        time.sleep(0.15)
                        pyperclip.copy(previous_clipboard)
                    except Exception:
                        pass


inbox = CommandInbox()
ui_injector = WindowsUIInjector(UI_CFG)

# ---------------- FastAPI 回调服务 (:9001) ----------------

callback_app = FastAPI(title="Agy Connector Callback", version="0.1.0")


class WeChatCommandPayload(BaseModel):
    task_id: Optional[str] = Field(default=None)
    action: str = Field(default="custom_instruction")
    text: str = Field(..., description="解析后的指令文本")
    raw_text: Optional[str] = Field(default=None)
    selected_option: Optional[dict[str, Any]] = Field(default=None)
    sender: str = Field(default="filehelper")
    timestamp: Optional[float] = Field(default=None)


@callback_app.get("/health")
def connector_health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "agy-connector",
        "bridge_url": BRIDGE_BASE_URL,
        "pending_commands": inbox.size(),
        "active_waiters": inbox.active_waiters,
        "ui_inject_enabled": ui_injector.enabled,
    }


@callback_app.post("/api/wechat_command")
def receive_wechat_command(payload: WeChatCommandPayload) -> dict[str, Any]:
    data = payload.model_dump()
    if data.get("timestamp") is None:
        data["timestamp"] = time.time()

    logger.info(
        "收到 Bridge 转发的微信指令 action=%s task_id=%s text=%s",
        data["action"],
        data.get("task_id"),
        data["text"][:100],
    )

    has_waiter = inbox.push(data)
    injected = False
    inject_detail = "skipped (active MCP waiter)"

    should_inject = ui_injector.enabled and (
        not ui_injector.only_when_no_waiter or not has_waiter
    )
    if should_inject:
        inject_prompt = (
            f"[来自微信的指令] {data['text']}\n"
            "（请在回复时同时调用 wechat_push_status 将简洁结果发回微信。）"
        )
        injected, inject_detail = ui_injector.inject(inject_prompt)

    return {
        "ok": True,
        "delivered_to_waiter": has_waiter,
        "injected": injected,
        "inject_detail": inject_detail,
    }


class _BackgroundUvicornServer(uvicorn.Server):
    """在后台子线程运行 uvicorn 时禁用信号处理器注册。"""

    def install_signal_handlers(self) -> None:
        return


def _build_stderr_uvicorn_log_config() -> dict[str, Any]:
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "format": "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            }
        },
        "handlers": {
            "stderr": {
                "class": "logging.StreamHandler",
                "formatter": "default",
                "stream": "ext://sys.stderr",
            }
        },
        "loggers": {
            "uvicorn": {"handlers": ["stderr"], "level": LOG_LEVEL, "propagate": False},
            "uvicorn.error": {"handlers": ["stderr"], "level": LOG_LEVEL, "propagate": False},
            "uvicorn.access": {"handlers": ["stderr"], "level": LOG_LEVEL, "propagate": False},
        },
    }


def start_callback_server_in_background() -> _BackgroundUvicornServer:
    config = uvicorn.Config(
        callback_app,
        host=CONNECTOR_HOST,
        port=CONNECTOR_PORT,
        log_config=_build_stderr_uvicorn_log_config(),
        access_log=True,
    )
    server = _BackgroundUvicornServer(config)
    thread = threading.Thread(
        target=server.run,
        name="agy-connector-http",
        daemon=True,
    )
    thread.start()
    logger.info(
        "Agy Connector 回调服务已启动: http://%s:%s",
        CONNECTOR_HOST,
        CONNECTOR_PORT,
    )
    return server


# ---------------- FastMCP 工具定义 (stdio) ----------------

mcp = FastMCP("agy-wechat-bridge")


def _post_to_bridge(path: str, body: dict[str, Any]) -> dict[str, Any]:
    url = f"{BRIDGE_BASE_URL}{path}"
    with httpx.Client(timeout=HTTP_TIMEOUT) as client:
        resp = client.post(url, json=body)
        resp.raise_for_status()
        return resp.json()


@mcp.tool()
def wechat_push_status(
    title: str,
    message: str,
    status: str = "running",
    task_id: str = "",
) -> str:
    """向个人微信（文件传输助手）推送 Antigravity 任务进度、完成摘要或异常告警。

    Args:
        title: 简短任务标题。
        message: 正文摘要（建议控制在 300 字以内以便手机阅读）。
        status: 任务状态，可选 running / waiting_input / completed / failed / cancelled。
        task_id: 可选任务 ID；留空则自动沿用当前任务或生成新 ID。
    """
    payload = {
        "task_id": task_id or None,
        "title": title,
        "message": message,
        "status": status,
    }
    try:
        res = _post_to_bridge("/api/push", payload)
        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        logger.error("推送微信状态失败: %s", exc)
        return json.dumps(
            {
                "ok": False,
                "error": f"无法连接 WeChat Bridge ({BRIDGE_BASE_URL}): {exc}",
            },
            ensure_ascii=False,
        )


@mcp.tool()
def wechat_ask_decision(
    title: str,
    question: str,
    options: list[str],
    wait_for_reply: bool = True,
    timeout_seconds: int = 300,
    task_id: str = "",
) -> str:
    """向微信推送带编号选项的决策问题，并可同步等待用户在微信中的回复。

    Args:
        title: 决策标题。
        question: 问题描述与上下文说明。
        options: 选项列表（例如 ["使用方案 A", "使用方案 B", "暂不修改"]）。
        wait_for_reply: 是否阻塞等待用户微信回复，默认 True。
        timeout_seconds: 等待超时时间（秒），默认 300 秒。
        task_id: 可选任务 ID。
    """
    payload = {
        "task_id": task_id or None,
        "title": title,
        "message": question,
        "status": "waiting_input",
        "options": options,
    }
    try:
        push_res = _post_to_bridge("/api/push", payload)
    except Exception as exc:
        logger.error("推送决策消息失败: %s", exc)
        return json.dumps(
            {
                "ok": False,
                "error": f"无法连接 WeChat Bridge ({BRIDGE_BASE_URL}): {exc}",
            },
            ensure_ascii=False,
        )

    resolved_task_id = str(push_res.get("task_id") or task_id)
    if not wait_for_reply:
        return json.dumps(
            {
                "ok": True,
                "task_id": resolved_task_id,
                "waited": False,
                "message": "问题已推送至微信，当前未阻塞等待回复。",
            },
            ensure_ascii=False,
        )

    reply = inbox.wait_for_command(
        task_id=resolved_task_id,
        timeout_seconds=timeout_seconds,
    )
    if reply is None:
        return json.dumps(
            {
                "ok": False,
                "timeout": True,
                "task_id": resolved_task_id,
                "message": f"等待微信回复超过 {timeout_seconds} 秒，请稍后重试或调用 wechat_get_pending_commands 检查。",
            },
            ensure_ascii=False,
        )

    return json.dumps(
        {
            "ok": True,
            "timeout": False,
            "task_id": resolved_task_id,
            "reply": reply,
        },
        ensure_ascii=False,
    )


@mcp.tool()
def wechat_wait_reply(
    task_id: str = "",
    timeout_seconds: int = 300,
) -> str:
    """阻塞等待下一条来自微信的用户回复或指令。"""
    reply = inbox.wait_for_command(
        task_id=task_id,
        timeout_seconds=timeout_seconds,
    )
    if reply is None:
        return json.dumps(
            {
                "ok": False,
                "timeout": True,
                "message": f"等待微信回复超过 {timeout_seconds} 秒。",
            },
            ensure_ascii=False,
        )
    return json.dumps({"ok": True, "reply": reply}, ensure_ascii=False)


@mcp.tool()
def wechat_get_pending_commands(consume: bool = True) -> str:
    """非阻塞获取已到达但尚未消费的微信指令列表。"""
    items = inbox.drain(consume=consume)
    return json.dumps(
        {"ok": True, "count": len(items), "commands": items},
        ensure_ascii=False,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Antigravity WeChat Connector")
    parser.add_argument(
        "--callback-only",
        action="store_true",
        help="仅启动 :9001 回调服务（不进入 MCP stdio 循环），便于本地 curl 联调。",
    )
    args = parser.parse_args()

    if args.callback_only:
        logger.info("以 --callback-only 模式启动回调服务...")
        uvicorn.run(
            callback_app,
            host=CONNECTOR_HOST,
            port=CONNECTOR_PORT,
            log_config=_build_stderr_uvicorn_log_config(),
        )
        return

    server = start_callback_server_in_background()
    try:
        mcp.run(transport="stdio")
    finally:
        server.should_exit = True


if __name__ == "__main__":
    main()
