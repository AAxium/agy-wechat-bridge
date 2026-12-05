"""微信 4.x（Weixin.exe）Windows UI Automation 驱动。

通过 UIAutomation 读写微信 4.x 主窗口控件，实现：
- 自动定位 Weixin.exe 主窗口（兼容 4.0 / 4.1 / 4.2.x Qt 窗口）
- 读取左侧会话列表
- 切换当前聊天会话（列表点击 / Ctrl+F 搜索兜底）
- 增量轮询右侧消息列表（自动跳过历史消息与机器人自身回环消息）
- 通过剪贴板 + Ctrl+V + Enter 发送文本消息

注意：本模块在任意线程调用 UIAutomation 时均使用
``uiautomation.UIAutomationInitializerInThread()`` 保证 COM 线程安全。
"""

from __future__ import annotations

import ctypes
import logging
import re
import subprocess
import threading
import time
from collections import deque
from ctypes import wintypes
from typing import Any, Callable, Optional

logger = logging.getLogger("agy.bridge.weixin4")

FILEHELPER_WXID = "filehelper"
FILEHELPER_NAMES = ("文件传输助手", "File Transfer", "filehelper")

# 纯时间戳/日期分隔行过滤正则（如 "02:15"、"昨天 14:20"、"2026年12月6日 02:15"）
_TIME_LINE_RE = re.compile(
    r"^(?:昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|\d{4}[年/-]\d{1,2}[月/-]\d{1,2}日?)?\s*\d{1,2}:\d{2}(?::\d{2})?$"
)


def is_weixin4_running() -> bool:
    """检测本机是否存在运行中的 Weixin.exe (微信 4.x) 进程。"""
    try:
        out = subprocess.check_output(
            ["tasklist", "/NH", "/FO", "CSV"],
            text=True,
            encoding="mbcs",
            errors="ignore",
            timeout=3.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).lower()
        return '"weixin.exe"' in out
    except Exception:
        return False


def _get_weixin4_pids() -> set[int]:
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq Weixin.exe", "/NH", "/FO", "CSV"],
            text=True,
            encoding="mbcs",
            errors="ignore",
            timeout=3.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return set()
    pids: set[int] = set()
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split(",")]
        if len(parts) >= 2 and parts[1].isdigit():
            pids.add(int(parts[1]))
    return pids


def _find_weixin_hwnd() -> Optional[int]:
    """查找微信 4.x 主窗口句柄（优先可见的最大窗口，其次隐藏的主窗口）。"""
    pids = _get_weixin4_pids()
    if not pids:
        return None

    user32 = ctypes.windll.user32
    candidates: list[tuple[int, bool, int, str, str]] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in pids:
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        title_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        user32.GetWindowTextW(hwnd, title_buf, 256)
        cls = cls_buf.value
        title = title_buf.value
        visible = bool(user32.IsWindowVisible(hwnd))
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
        if title in ("微信", "Weixin", "WeChat") or "QWindow" in cls or "Weixin" in cls:
            candidates.append((hwnd, visible, area, cls, title))
        return True

    user32.EnumWindows(_enum_cb, 0)
    if not candidates:
        return None

    # 优先选标题为 "微信"/"Weixin" 且可见面积最大的窗口
    def _score(item: tuple[int, bool, int, str, str]) -> tuple[int, int, int]:
        _hwnd, visible, area, _cls, title = item
        title_match = 1 if title in ("微信", "Weixin", "WeChat") else 0
        return (1 if visible else 0, title_match, area)

    candidates.sort(key=_score, reverse=True)
    return candidates[0][0]


class Weixin4Driver:
    """微信 4.x UI Automation 读写驱动。"""

    def __init__(self, poll_interval_seconds: float = 0.8) -> None:
        self.poll_interval_seconds = max(0.3, float(poll_interval_seconds))
        self._ui_lock = threading.RLock()
        self._hwnd: Optional[int] = None
        self._connected = False
        self._current_chat_name: str = "文件传输助手"

        # 增量消息基线
        self._seen_tail: deque[str] = deque(maxlen=60)
        self._baseline_initialized = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def hwnd(self) -> Optional[int]:
        return self._hwnd

    # ------------------------------------------------------------------
    # 连接 / 断开
    # ------------------------------------------------------------------
    def connect(self) -> tuple[bool, str]:
        try:
            import uiautomation as auto  # type: ignore
        except ImportError as exc:
            return False, f"未安装 uiautomation（pip install uiautomation）: {exc}"

        if not is_weixin4_running():
            return False, "未检测到正在运行的微信 4.x（Weixin.exe），请先打开并登录电脑版微信。"

        with self._ui_lock:
            hwnd = _find_weixin_hwnd()
            if not hwnd:
                return False, "已检测到 Weixin.exe 进程，但未找到主窗口，请先从系统托盘打开微信主界面并完成登录。"

            user32 = ctypes.windll.user32
            if not user32.IsWindowVisible(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                time.sleep(0.3)

            with auto.UIAutomationInitializerInThread():
                win = auto.ControlFromHandle(hwnd)
                if win is None or not win.Exists(1.0):
                    return False, "无法通过 UIAutomation 附着到微信 4.x 主窗口，请确认微信未被系统权限隔离。"

                # 检测是否在登录界面（存在"登录"按钮且无聊天列表）
                session_list = self._find_session_list(win)
                if session_list is None:
                    return (
                        False,
                        "已找到微信 4.x 窗口，但未检测到会话列表。"
                        "请确认微信已扫码登录并处于主聊天界面（未最小化到托盘）。",
                    )

            self._hwnd = hwnd
            self._connected = True
            self._baseline_initialized = False
            self._seen_tail.clear()
            return True, f"已通过 UIAutomation 连接微信 4.x 主窗口 (hwnd={hwnd})"

    def disconnect(self) -> None:
        with self._ui_lock:
            self._connected = False
            self._hwnd = None
            self._baseline_initialized = False
            self._seen_tail.clear()

    # ------------------------------------------------------------------
    # 窗口与控件定位（需在 UIAutomationInitializerInThread 内调用）
    # ------------------------------------------------------------------
    def _get_window(self, auto: Any, restore_if_hidden: bool = False) -> Any:
        if not self._hwnd or not ctypes.windll.user32.IsWindow(self._hwnd):
            self._hwnd = _find_weixin_hwnd()
        if not self._hwnd:
            return None
        user32 = ctypes.windll.user32
        if restore_if_hidden:
            if user32.IsIconic(self._hwnd) or not user32.IsWindowVisible(self._hwnd):
                user32.ShowWindow(self._hwnd, 9)  # SW_RESTORE
                time.sleep(0.25)
        win = auto.ControlFromHandle(self._hwnd)
        if win is not None and win.Exists(0.5):
            return win
        return None

    @staticmethod
    def _iter_controls(root: Any, target_types: set[str], max_depth: int = 8) -> list[Any]:
        result: list[Any] = []
        stack: list[tuple[Any, int]] = [(root, 0)]
        while stack:
            ctrl, depth = stack.pop()
            if depth > max_depth:
                continue
            try:
                ctype = ctrl.ControlTypeName
            except Exception:
                continue
            if ctype in target_types:
                result.append(ctrl)
                # ListControl 内部往往有大量 ListItem，不再往里递归找顶层容器
                if ctype == "ListControl":
                    continue
            if depth < max_depth:
                try:
                    children = ctrl.GetChildren()
                except Exception:
                    children = []
                for ch in reversed(children):
                    stack.append((ch, depth + 1))
        return result

    def _find_session_list(self, win: Any) -> Any:
        lists = self._iter_controls(win, {"ListControl"}, max_depth=8)
        if not lists:
            return None

        # 优先按 Name 精确匹配
        for lst in lists:
            name = (lst.Name or "").lower()
            if any(k in name for k in ("会话", "session", "聊天列表", "chat")):
                return lst

        # 按几何位置启发式：位于窗口左半侧、高度较大的 ListControl
        try:
            wrect = win.BoundingRectangle
            mid_x = (wrect.left + wrect.right) / 2
        except Exception:
            return lists[0]

        left_lists = []
        for lst in lists:
            try:
                r = lst.BoundingRectangle
                h = r.bottom - r.top
                if h >= 150 and r.left < mid_x:
                    left_lists.append((r.left, -h, lst))
            except Exception:
                continue
        if left_lists:
            left_lists.sort(key=lambda x: (x[0], x[1]))
            return left_lists[0][2]
        return lists[0]

    def _find_message_list(self, win: Any, session_list: Any = None) -> Any:
        lists = self._iter_controls(win, {"ListControl"}, max_depth=8)
        if not lists:
            return None

        for lst in lists:
            name = (lst.Name or "").lower()
            if any(k in name for k in ("消息", "message", "聊天记录")):
                return lst

        session_right = 0
        if session_list is not None:
            try:
                session_right = session_list.BoundingRectangle.right
            except Exception:
                session_right = 0

        try:
            wrect = win.BoundingRectangle
            mid_x = max(session_right - 10, (wrect.left + wrect.right) * 0.35)
        except Exception:
            mid_x = session_right

        right_lists = []
        for lst in lists:
            if session_list is not None and lst == session_list:
                continue
            try:
                r = lst.BoundingRectangle
                h = r.bottom - r.top
                w = r.right - r.left
                if h >= 120 and w >= 180 and r.left >= mid_x - 30:
                    right_lists.append((-w * h, lst))
            except Exception:
                continue
        if right_lists:
            right_lists.sort(key=lambda x: x[0])
            return right_lists[0][1]
        return None

    def _find_input_box(self, win: Any, session_list: Any = None) -> Any:
        edits = self._iter_controls(win, {"EditControl", "DocumentControl"}, max_depth=8)
        if not edits:
            return None

        session_right = 0
        if session_list is not None:
            try:
                session_right = session_list.BoundingRectangle.right
            except Exception:
                session_right = 0

        candidates = []
        for ed in edits:
            name = (ed.Name or "").lower()
            if any(k in name for k in ("搜索", "search")):
                continue
            try:
                r = ed.BoundingRectangle
                w = r.right - r.left
                h = r.bottom - r.top
                if w >= 120 and h >= 20 and r.left >= session_right - 30:
                    candidates.append((-r.bottom, -w * h, ed))
            except Exception:
                continue
        if candidates:
            candidates.sort(key=lambda x: (x[0], x[1]))
            return candidates[0][2]
        return None

    # ------------------------------------------------------------------
    # 会话列表与切换
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_session_name(raw_name: str) -> str:
        """从微信 4.x 会话列表项文本中提取会话名称。"""
        text = (raw_name or "").strip()
        if not text:
            return ""
        first_line = text.splitlines()[0].strip()
        # 去掉末尾未读数提示（如 "文件传输助手 2条未读"）
        first_line = re.sub(r"\s+\d+条未读.*$", "", first_line).strip()
        return first_line

    def get_sessions(self) -> list[dict[str, str]]:
        """从左侧会话列表读取当前可见会话，始终包含文件传输助手。"""
        import uiautomation as auto  # type: ignore

        result: list[dict[str, str]] = [
            {"wxid": FILEHELPER_WXID, "name": "文件传输助手", "remark": "", "code": ""}
        ]
        seen = {FILEHELPER_WXID, *FILEHELPER_NAMES}

        with self._ui_lock:
            with auto.UIAutomationInitializerInThread():
                win = self._get_window(auto, restore_if_hidden=False)
                if win is None:
                    return result
                session_list = self._find_session_list(win)
                if session_list is None:
                    return result
                try:
                    items = session_list.GetChildren()
                except Exception:
                    return result
                for item in items:
                    name = self._clean_session_name(getattr(item, "Name", "") or "")
                    if not name or name in seen:
                        continue
                    seen.add(name)
                    result.append({"wxid": name, "name": name, "remark": "", "code": ""})
        return result

    @staticmethod
    def _target_display_names(target_wxid: str) -> tuple[str, ...]:
        if target_wxid == FILEHELPER_WXID:
            return FILEHELPER_NAMES
        return (target_wxid,)

    def ensure_session_open(self, target_wxid: str) -> bool:
        """确保目标会话已在微信 4.x 中打开。"""
        import uiautomation as auto  # type: ignore

        names = self._target_display_names(target_wxid)
        primary_name = names[0]

        with self._ui_lock:
            with auto.UIAutomationInitializerInThread():
                win = self._get_window(auto, restore_if_hidden=True)
                if win is None:
                    return False

                session_list = self._find_session_list(win)
                if session_list is not None:
                    try:
                        for item in session_list.GetChildren():
                            item_name = self._clean_session_name(getattr(item, "Name", "") or "")
                            if item_name in names or any(n in item_name for n in names):
                                try:
                                    item.Click(simulateMove=False)
                                    time.sleep(0.2)
                                    self._current_chat_name = item_name
                                    return True
                                except Exception:
                                    pass
                    except Exception:
                        pass

                # 兜底：使用 Ctrl+F 搜索会话并回车打开
                try:
                    import pyperclip  # type: ignore

                    win.SetActive()
                    time.sleep(0.15)
                    prev_clip = None
                    try:
                        prev_clip = pyperclip.paste()
                    except Exception:
                        pass
                    try:
                        auto.SendKeys("{Ctrl}f", waitTime=0.15)
                        pyperclip.copy(primary_name)
                        time.sleep(0.05)
                        auto.SendKeys("{Ctrl}v", waitTime=0.35)
                        auto.SendKeys("{Enter}", waitTime=0.25)
                        self._current_chat_name = primary_name
                        return True
                    finally:
                        if prev_clip is not None:
                            try:
                                time.sleep(0.1)
                                pyperclip.copy(prev_clip)
                            except Exception:
                                pass
                except Exception as exc:
                    logger.warning("通过搜索切换微信 4.x 会话失败: %s", exc)
                    return False

    # ------------------------------------------------------------------
    # 读取消息与增量检测
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_item_text(item: Any) -> str:
        """提取单条消息 ListItem 的可读文本内容。"""
        name = (getattr(item, "Name", "") or "").strip()
        if name and not _TIME_LINE_RE.match(name):
            return name

        parts: list[str] = []
        stack = [item]
        visited = 0
        while stack and visited < 30:
            ctrl = stack.pop()
            visited += 1
            try:
                ctype = ctrl.ControlTypeName
                txt = (ctrl.Name or "").strip()
                if ctype in ("TextControl", "EditControl", "DocumentControl") and txt:
                    if not _TIME_LINE_RE.match(txt) and txt not in parts:
                        parts.append(txt)
                for ch in reversed(ctrl.GetChildren()):
                    stack.append(ch)
            except Exception:
                continue
        return "\n".join(parts).strip()

    def _read_visible_messages(self, auto: Any) -> list[str]:
        win = self._get_window(auto, restore_if_hidden=False)
        if win is None:
            return []
        session_list = self._find_session_list(win)
        msg_list = self._find_message_list(win, session_list=session_list)
        if msg_list is None:
            return []
        try:
            items = msg_list.GetChildren()
        except Exception:
            return []
        texts: list[str] = []
        # 只看最近 25 条，减少 UIA 遍历开销
        for item in items[-25:]:
            txt = self._extract_item_text(item)
            if txt:
                texts.append(txt)
        return texts

    def reset_baseline(self) -> None:
        with self._ui_lock:
            self._baseline_initialized = False
            self._seen_tail.clear()

    def poll_new_messages(self) -> list[str]:
        """轮询并返回自上次轮询以来新出现的消息文本列表。"""
        import uiautomation as auto  # type: ignore

        with self._ui_lock:
            if not self._connected:
                return []
            with auto.UIAutomationInitializerInThread():
                current = self._read_visible_messages(auto)

            if not current:
                return []

            if not self._baseline_initialized:
                self._seen_tail.clear()
                for msg in current:
                    self._seen_tail.append(msg)
                self._baseline_initialized = True
                return []

            prev = list(self._seen_tail)
            # 通过最长后缀匹配找出新追加的消息
            overlap = 0
            max_k = min(len(prev), len(current))
            for k in range(max_k, 0, -1):
                if prev[-k:] == current[:k]:
                    overlap = k
                    break

            if overlap == 0 and prev:
                # 尝试匹配最后一条旧消息在新列表中的最后出现位置
                last_old = prev[-1]
                for idx in range(len(current) - 1, -1, -1):
                    if current[idx] == last_old:
                        overlap = idx + 1
                        break

            new_msgs = current[overlap:]
            if new_msgs:
                for m in new_msgs:
                    self._seen_tail.append(m)
            return new_msgs

    # ------------------------------------------------------------------
    # 发送文本
    # ------------------------------------------------------------------
    def send_text(self, text: str, target_wxid: str) -> bool:
        import pyperclip  # type: ignore
        import uiautomation as auto  # type: ignore

        content = (text or "").strip()
        if not content:
            return False

        with self._ui_lock:
            if not self._connected:
                return False

            # 确保目标会话已打开
            names = self._target_display_names(target_wxid)
            if self._current_chat_name not in names:
                self.ensure_session_open(target_wxid)

            with auto.UIAutomationInitializerInThread():
                win = self._get_window(auto, restore_if_hidden=True)
                if win is None:
                    logger.warning("发送失败：未找到微信 4.x 主窗口")
                    return False

                try:
                    win.SetActive()
                except Exception:
                    pass
                time.sleep(0.15)

                session_list = self._find_session_list(win)
                input_box = self._find_input_box(win, session_list=session_list)
                if input_box is None:
                    logger.warning("发送失败：未定位到微信 4.x 消息输入框")
                    return False

                prev_clip = None
                try:
                    prev_clip = pyperclip.paste()
                except Exception:
                    pass

                try:
                    input_box.Click(simulateMove=False)
                    time.sleep(0.1)
                    pyperclip.copy(content)
                    time.sleep(0.05)
                    auto.SendKeys("{Ctrl}v", waitTime=0.15)
                    auto.SendKeys("{Enter}", waitTime=0.15)
                    # 记录到基线，避免下一次轮询把刚发出的消息当成新收到消息
                    self._seen_tail.append(content)
                    return True
                except Exception as exc:
                    logger.exception("微信 4.x UIA 发送消息异常: %s", exc)
                    return False
                finally:
                    if prev_clip is not None:
                        try:
                            time.sleep(0.1)
                            pyperclip.copy(prev_clip)
                        except Exception:
                            pass
