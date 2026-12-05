"""微信 4.x（Weixin.exe）视觉 + 快捷键驱动（无需 DLL 注入 / 无需 UIA 子控件）。

微信 4.x 使用自绘 GPU 画布（MMUIRenderSubWindowHW），不暴露 UIA 子控件树。
本驱动采用纯用户态安全方案：
- 窗口发现：通过 Win32 EnumWindows 定位 Weixin.exe 主聊天窗口（宽 >= 500, 高 >= 360）
- 切换会话：激活窗口 -> Ctrl+F -> 剪贴板粘贴目标名称 -> Enter
- 发送消息：点击右侧底部输入框相对坐标 -> 剪贴板粘贴 -> Enter（并自动恢复原剪贴板）
- 接收消息：定时截取右侧消息区域，仅当画面像素发生变化时触发本地 RapidOCR 识别新增文本
- 会话列表：始终包含「文件传输助手」，并对左侧会话栏做一次性 OCR 提取可见会话名称
"""

from __future__ import annotations

import ctypes
import hashlib
import logging
import re
import subprocess
import threading
import time
from collections import deque
from ctypes import wintypes
from typing import Any, Optional

logger = logging.getLogger("agy.bridge.weixin4")

FILEHELPER_WXID = "filehelper"
FILEHELPER_NAMES = ("文件传输助手", "File Transfer", "filehelper")

# 时间戳与系统提示过滤
_TIME_LINE_RE = re.compile(
    r"^(?:昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|\d{4}[年/-]\d{1,2}[月/-]\d{1,2}日?)?\s*\d{1,2}:\d{2}(?::\d{2})?$"
)
_BOT_NOISE_SUBSTRINGS = (
    "[Agy]",
    "状态:",
    "ID: task-",
    "--------------------",
    "请选择回复序号",
    "已收到选择",
    "指令已转发至",
    "当前暂无活跃任务",
    "微信指令帮助",
    "待选选项",
    "未能连接到",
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


def _get_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return (rect.left, rect.top, rect.right, rect.bottom)


def _find_weixin_hwnd() -> Optional[int]:
    """查找微信 4.x 主窗口句柄（优先已登录的大尺寸主窗口）。"""
    pids = _get_weixin4_pids()
    if not pids:
        return None

    user32 = ctypes.windll.user32
    candidates: list[tuple[int, bool, int, int, int, str]] = []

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
        left, top, right, bottom = _get_window_rect(hwnd)
        w = max(0, right - left)
        h = max(0, bottom - top)
        if title in ("微信", "Weixin", "WeChat") or "QWindow" in cls or "Weixin" in cls:
            candidates.append((hwnd, visible, w, h, w * h, title))
        return True

    user32.EnumWindows(_enum_cb, 0)
    if not candidates:
        return None

    def _score(item: tuple[int, bool, int, int, int, str]) -> tuple[int, int, int]:
        _hwnd, visible, w, h, area, title = item
        title_match = 1 if title in ("微信", "Weixin", "WeChat") else 0
        return (1 if visible else 0, title_match, area)

    candidates.sort(key=_score, reverse=True)
    return candidates[0][0]


def _activate_hwnd(hwnd: int) -> None:
    """将目标窗口恢复并置前（处理 Windows 前台锁）。"""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    if user32.IsIconic(hwnd) or not user32.IsWindowVisible(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        time.sleep(0.2)

    fg = user32.GetForegroundWindow()
    if fg == hwnd:
        return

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
    time.sleep(0.15)


class Weixin4Driver:
    """微信 4.x 视觉 (RapidOCR) + 快捷键驱动。"""

    def __init__(self, poll_interval_seconds: float = 1.2) -> None:
        self.poll_interval_seconds = max(0.5, float(poll_interval_seconds))
        self._ui_lock = threading.RLock()
        self._hwnd: Optional[int] = None
        self._connected = False
        self._current_chat_name: str = ""
        self._ocr: Any = None

        # 增量检测状态
        self._last_img_hash: str = ""
        self._seen_tail: deque[str] = deque(maxlen=80)
        self._recent_sent_lines: deque[tuple[str, float]] = deque(maxlen=120)
        self._baseline_initialized = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def hwnd(self) -> Optional[int]:
        return self._hwnd

    def _get_ocr(self) -> Any:
        if self._ocr is None:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

            self._ocr = RapidOCR()
        return self._ocr

    # ------------------------------------------------------------------
    # 连接 / 断开
    # ------------------------------------------------------------------
    def connect(self) -> tuple[bool, str]:
        try:
            import PIL.ImageGrab  # noqa: F401
            import pyautogui  # noqa: F401
            import pyperclip  # noqa: F401
        except ImportError as exc:
            return False, f"缺少桌面操作依赖 (pillow/pyautogui/pyperclip): {exc}"

        if not is_weixin4_running():
            return False, "未检测到正在运行的微信 4.x（Weixin.exe），请先打开并登录电脑版微信。"

        with self._ui_lock:
            hwnd = _find_weixin_hwnd()
            if not hwnd:
                return False, "已检测到 Weixin.exe 进程，但未找到主窗口，请从系统托盘打开微信主界面。"

            user32 = ctypes.windll.user32
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                time.sleep(0.3)

            left, top, right, bottom = _get_window_rect(hwnd)
            w, h = right - left, bottom - top
            if w < 480 or h < 360:
                return (
                    False,
                    f"检测到微信窗口尺寸较小 ({w}x{h})，可能仍处于扫码登录界面。"
                    "请先完成登录进入主聊天界面后再点击连接。",
                )

            # 预热 OCR 引擎（若未安装 rapidocr 仍可仅用发送模式）
            ocr_note = "已启用本地 RapidOCR 收消息"
            try:
                self._get_ocr()
            except Exception as exc:
                logger.warning("RapidOCR 初始化失败，将仅支持发送消息: %s", exc)
                ocr_note = "仅发送模式（未加载 RapidOCR）"

            self._hwnd = hwnd
            self._connected = True
            self._current_chat_name = ""
            self._last_img_hash = ""
            self._baseline_initialized = False
            self._seen_tail.clear()
            return True, f"已连接微信 4.x 主窗口 ({w}x{h}) · {ocr_note}"

    def disconnect(self) -> None:
        with self._ui_lock:
            self._connected = False
            self._hwnd = None
            self._current_chat_name = ""
            self._last_img_hash = ""
            self._baseline_initialized = False
            self._seen_tail.clear()

    def _valid_hwnd(self) -> Optional[int]:
        if self._hwnd and ctypes.windll.user32.IsWindow(self._hwnd):
            return self._hwnd
        self._hwnd = _find_weixin_hwnd()
        return self._hwnd

    # ------------------------------------------------------------------
    # 会话列表与切换
    # ------------------------------------------------------------------
    @staticmethod
    def _target_display_names(target_wxid: str) -> tuple[str, ...]:
        if target_wxid == FILEHELPER_WXID:
            return FILEHELPER_NAMES
        return (target_wxid,)

    def get_sessions(self) -> list[dict[str, str]]:
        """返回文件传输助手 + 左侧会话栏 OCR 识别到的可见会话。"""
        result: list[dict[str, str]] = [
            {"wxid": FILEHELPER_WXID, "name": "文件传输助手", "remark": "", "code": ""}
        ]
        seen = {FILEHELPER_WXID, *FILEHELPER_NAMES}

        with self._ui_lock:
            hwnd = self._valid_hwnd()
            if not hwnd:
                return result
            user32 = ctypes.windll.user32
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return result
            left, top, right, bottom = _get_window_rect(hwnd)
            w, h = right - left, bottom - top
            if w < 480 or h < 360:
                return result

            try:
                import numpy as np  # type: ignore
                from PIL import ImageGrab  # type: ignore

                # 微信 4.x 左侧会话栏区域（避开最左图标栏+头像约 95px 与顶部搜索框 65px）
                sx1 = left + 95
                sy1 = top + 65
                sx2 = left + min(310, int(w * 0.34))
                sy2 = bottom - 20
                if sx2 <= sx1 + 40 or sy2 <= sy1 + 40:
                    return result

                img = ImageGrab.grab(bbox=(sx1, sy1, sx2, sy2), all_screens=True)
                ocr = self._get_ocr()
                items, _ = ocr(np.array(img))
                if not items:
                    return result

                for _box, text, score in items:
                    try:
                        conf = float(score)
                    except (TypeError, ValueError):
                        conf = 1.0
                    if conf < 0.65:
                        continue
                    name = (text or "").strip()
                    if (
                        not name
                        or len(name) > 24
                        or name in seen
                        or _TIME_LINE_RE.match(name)
                        or name.isdigit()
                    ):
                        continue
                    seen.add(name)
                    result.append({"wxid": name, "name": name, "remark": "", "code": ""})
            except Exception as exc:
                logger.warning("左侧会话栏 OCR 提取失败（将仅返回文件传输助手）: %s", exc)
        return result

    def ensure_session_open(self, target_wxid: str) -> bool:
        """通过 Ctrl+F 搜索并打开目标会话（如文件传输助手）。"""
        import pyautogui  # type: ignore
        import pyperclip  # type: ignore

        names = self._target_display_names(target_wxid)
        primary_name = names[0]

        with self._ui_lock:
            hwnd = self._valid_hwnd()
            if not hwnd:
                return False

            _activate_hwnd(hwnd)
            prev_clip = None
            try:
                prev_clip = pyperclip.paste()
            except Exception:
                pass

            try:
                pyautogui.hotkey("ctrl", "f")
                time.sleep(0.2)
                pyperclip.copy(primary_name)
                time.sleep(0.05)
                pyautogui.hotkey("ctrl", "v")
                time.sleep(0.45)
                pyautogui.press("enter")
                time.sleep(0.3)
                self._current_chat_name = primary_name
                self.reset_baseline()
                logger.info("已通过搜索切换微信 4.x 会话至: %s", primary_name)
                return True
            except Exception as exc:
                logger.warning("切换微信 4.x 会话失败: %s", exc)
                return False
            finally:
                if prev_clip is not None:
                    try:
                        time.sleep(0.1)
                        pyperclip.copy(prev_clip)
                    except Exception:
                        pass

    # ------------------------------------------------------------------
    # 消息截图与 OCR 增量检测
    # ------------------------------------------------------------------
    def reset_baseline(self) -> None:
        with self._ui_lock:
            self._last_img_hash = ""
            self._baseline_initialized = False
            self._seen_tail.clear()

    def _record_sent_lines(self, content: str) -> None:
        now = time.time()
        for line in content.splitlines():
            s = line.strip()
            if s:
                self._recent_sent_lines.append((s, now))

    def _is_bot_or_sent_line(self, line: str) -> bool:
        s = line.strip()
        if not s or _TIME_LINE_RE.match(s):
            return True
        for marker in _BOT_NOISE_SUBSTRINGS:
            if marker in s:
                return True
        now = time.time()
        for sent, ts in self._recent_sent_lines:
            if now - ts <= 120.0 and (s == sent or (len(s) >= 4 and s in sent)):
                return True
        return False

    def _grab_message_area(self, hwnd: int) -> Any:
        from PIL import ImageGrab  # type: ignore

        left, top, right, bottom = _get_window_rect(hwnd)
        w, h = right - left, bottom - top
        if w < 480 or h < 360:
            return None

        # 右侧消息区域：跳过左侧导航+会话栏 (~315px)、顶部标题栏 (62px)、底部输入框 (185px)
        x1 = left + min(315, int(w * 0.34))
        y1 = top + 62
        x2 = right - 18
        y2 = bottom - 185
        if x2 <= x1 + 120 or y2 <= y1 + 80:
            return None
        return ImageGrab.grab(bbox=(x1, y1, x2, y2), all_screens=True)

    @staticmethod
    def _image_hash(img: Any) -> str:
        small = img.convert("L").resize((160, 120))
        return hashlib.md5(small.tobytes()).hexdigest()

    def _ocr_lines(self, img: Any) -> list[str]:
        import numpy as np  # type: ignore

        ocr = self._get_ocr()
        items, _ = ocr(np.array(img))
        if not items:
            return []
        lines: list[str] = []
        for _box, text, score in items:
            try:
                conf = float(score)
            except (TypeError, ValueError):
                conf = 1.0
            if conf < 0.65:
                continue
            s = (text or "").strip()
            if s and not _TIME_LINE_RE.match(s):
                lines.append(s)
        return lines

    def poll_new_messages(self) -> list[str]:
        """当消息区画面发生变化时，运行本地 RapidOCR 提取新增的用户消息。"""
        with self._ui_lock:
            if not self._connected:
                return []
            hwnd = self._valid_hwnd()
            if not hwnd:
                return []

            user32 = ctypes.windll.user32
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return []

            try:
                img = self._grab_message_area(hwnd)
            except Exception:
                return []
            if img is None:
                return []

            cur_hash = self._image_hash(img)
            if cur_hash == self._last_img_hash and self._baseline_initialized:
                return []
            self._last_img_hash = cur_hash

            try:
                lines = self._ocr_lines(img)
            except Exception as exc:
                logger.warning("RapidOCR 识别异常: %s", exc)
                return []

            if not self._baseline_initialized:
                self._seen_tail.clear()
                for ln in lines:
                    self._seen_tail.append(ln)
                self._baseline_initialized = True
                return []

            if not lines:
                return []

            prev = list(self._seen_tail)
            overlap = 0
            max_k = min(len(prev), len(lines))
            for k in range(max_k, 0, -1):
                if prev[-k:] == lines[:k]:
                    overlap = k
                    break
            if overlap == 0 and prev:
                last_old = prev[-1]
                for idx in range(len(lines) - 1, -1, -1):
                    if lines[idx] == last_old:
                        overlap = idx + 1
                        break

            raw_new = lines[overlap:]
            for ln in raw_new:
                self._seen_tail.append(ln)

            filtered = [ln for ln in raw_new if not self._is_bot_or_sent_line(ln)]
            if not filtered:
                return []
            # 同一批出现的多行合并为一条回复文本
            return ["\n".join(filtered)]

    # ------------------------------------------------------------------
    # 发送文本
    # ------------------------------------------------------------------
    def send_text(self, text: str, target_wxid: str) -> bool:
        import pyautogui  # type: ignore
        import pyperclip  # type: ignore

        content = (text or "").strip()
        if not content:
            return False

        with self._ui_lock:
            if not self._connected:
                return False
            hwnd = self._valid_hwnd()
            if not hwnd:
                logger.warning("发送失败：未找到微信 4.x 主窗口")
                return False

            names = self._target_display_names(target_wxid)
            if self._current_chat_name not in names:
                self.ensure_session_open(target_wxid)

            _activate_hwnd(hwnd)
            left, top, right, bottom = _get_window_rect(hwnd)
            w, h = right - left, bottom - top
            if w < 480 or h < 360:
                return False

            # 点击右侧底部输入区中心（避开左侧会话栏、上方工具栏和右下发送按钮）
            click_x = int(left + max(350, w * 0.55))
            click_y = int(bottom - 95)

            prev_clip = None
            try:
                prev_clip = pyperclip.paste()
            except Exception:
                pass

            try:
                self._record_sent_lines(content)
                pyautogui.click(click_x, click_y)
                time.sleep(0.1)
                pyperclip.copy(content)
                time.sleep(0.05)
                pyautogui.hotkey("ctrl", "v")
                time.sleep(0.15)
                pyautogui.press("enter")
                time.sleep(0.25)

                # 发送后刷新截图基线，防止下一次轮询把刚发出的气泡当作新消息
                try:
                    img = self._grab_message_area(hwnd)
                    if img is not None:
                        self._last_img_hash = self._image_hash(img)
                except Exception:
                    pass
                return True
            except Exception as exc:
                logger.exception("微信 4.x 发送消息异常: %s", exc)
                return False
            finally:
                if prev_clip is not None:
                    try:
                        time.sleep(0.1)
                        pyperclip.copy(prev_clip)
                    except Exception:
                        pass
