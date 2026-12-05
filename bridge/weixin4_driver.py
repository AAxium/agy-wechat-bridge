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
    "等待回复时",
    "空闲时发新指令",
    "查询当前状态",
    "取消当前任务",
    "查看帮助",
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


def _enable_dpi_awareness() -> None:
    """启用 Per-Monitor V2 DPI 感知，确保抓图与点击在任意缩放与多屏下一致。"""
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _get_dpi_scale(hwnd: int) -> float:
    try:
        dpi = ctypes.windll.user32.GetDpiForWindow(hwnd)
        if dpi and dpi > 0:
            return float(dpi) / 96.0
    except Exception:
        pass
    return 1.0


def _click_physical(x: int, y: int) -> None:
    """Win32 物理像素点击，兼容多屏负坐标与任意 DPI 缩放。"""
    user32 = ctypes.windll.user32
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    user32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.03)
    user32.mouse_event(0x0004, 0, 0, 0, 0)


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
        _enable_dpi_awareness()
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

    @staticmethod
    def _detect_chat_layout(
        full_img: Any,
        w: int,
        h: int,
        dpi_scale: float = 1.0,
    ) -> tuple[int, int, int]:
        """自动检测微信 4.x 窗口的 (chat_left, header_bottom, input_top) 相对坐标。

        结合 NumPy 边缘梯度检测真实分割线，并带 DPI 比例兜底，适配任意分辨率/缩放/窗口拖拽大小。
        """
        default_chat_left = min(int(round(310 * dpi_scale)), int(w * 0.34))
        default_header_bottom = min(int(round(58 * dpi_scale)), int(h * 0.14))
        default_input_top = h - min(int(round(138 * dpi_scale)), int(h * 0.28))

        if full_img is None:
            return default_chat_left, default_header_bottom, default_input_top

        try:
            import numpy as np  # type: ignore

            gray = np.asarray(full_img.convert("L"), dtype=np.float32)
            gh, gw = gray.shape
            if gh < 200 or gw < 300:
                return default_chat_left, default_header_bottom, default_input_top

            # 1. 检测左侧会话栏与右侧聊天区的竖向分割线 (20% ~ 45% 宽度)
            vx1, vx2 = int(gw * 0.20), int(gw * 0.45)
            vy1, vy2 = int(gh * 0.15), int(gh * 0.85)
            chat_left = default_chat_left
            if vx2 > vx1 + 10 and vy2 > vy1 + 40:
                band = gray[vy1:vy2, vx1:vx2]
                # 分割线特征：列内像素方差极小，且与相邻列有明显灰度跳变
                col_diff = np.abs(np.diff(band, axis=1)).mean(axis=0)
                col_std = band[:, :-1].std(axis=0)
                score = col_diff / (col_std + 4.0)
                best_i = int(np.argmax(score))
                if float(score[best_i]) > 0.35 and float(col_diff[best_i]) > 2.0:
                    chat_left = vx1 + best_i + 1

            # 2. 检测右侧消息区与底部输入框的横向分割线 (52% ~ 86% 高度)
            hx1 = min(gw - 20, chat_left + 15)
            hx2 = gw - 15
            hy1, hy2 = int(gh * 0.52), int(gh * 0.86)
            input_top = default_input_top
            if hx2 > hx1 + 60 and hy2 > hy1 + 20:
                hband = gray[hy1:hy2, hx1:hx2]
                row_diff = np.abs(np.diff(hband, axis=0)).mean(axis=1)
                row_std = hband[:-1, :].std(axis=1)
                hscore = row_diff / (row_std + 4.0)
                best_j = int(np.argmax(hscore))
                if float(hscore[best_j]) > 0.35 and float(row_diff[best_j]) > 2.0:
                    input_top = hy1 + best_j + 1

            # 安全范围保护
            chat_left = max(int(w * 0.18), min(chat_left, int(w * 0.48)))
            input_top = max(int(h * 0.50), min(input_top, h - max(70, int(75 * dpi_scale))))
            return chat_left, default_header_bottom, input_top
        except Exception:
            return default_chat_left, default_header_bottom, default_input_top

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
            if w < 420 or h < 320:
                return result

            try:
                import numpy as np  # type: ignore

                dpi_scale = _get_dpi_scale(hwnd)
                full_img = self._capture_window_pil(hwnd)
                if full_img is None:
                    return result
                chat_left, header_bottom, _input_top = self._detect_chat_layout(
                    full_img, w, h, dpi_scale
                )
                sx1 = int(round(90 * dpi_scale))
                sy1 = header_bottom
                sx2 = max(sx1 + 60, chat_left - 6)
                sy2 = h - int(round(16 * dpi_scale))
                if sx2 <= sx1 + 40 or sy2 <= sy1 + 40:
                    return result

                img = full_img.crop((sx1, sy1, sx2, sy2))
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

    @staticmethod
    def _capture_window_pil(hwnd: int) -> Any:
        """使用 PrintWindow(PW_RENDERFULLCONTENT) 抓取指定窗口自身画面，避免被其他窗口遮挡。"""
        import win32gui  # type: ignore
        import win32ui  # type: ignore
        from PIL import Image  # type: ignore

        left, top, right, bottom = _get_window_rect(hwnd)
        w, h = right - left, bottom - top
        if w <= 0 or h <= 0:
            return None

        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(mfc_dc, w, h)
        save_dc.SelectObject(bitmap)
        try:
            # PW_RENDERFULLCONTENT = 2，支持 DirectComposition / Qt GPU 窗口
            ok = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 2)
            if not ok:
                return None
            bmpinfo = bitmap.GetInfo()
            bmpstr = bitmap.GetBitmapBits(True)
            img = Image.frombuffer(
                "RGB",
                (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
                bmpstr,
                "raw",
                "BGRX",
                0,
                1,
            )
            return img
        finally:
            win32gui.DeleteObject(bitmap.GetHandle())
            save_dc.DeleteDC()
            mfc_dc.DeleteDC()
            win32gui.ReleaseDC(hwnd, hwnd_dc)

    def _grab_message_area(self, hwnd: int) -> Any:
        left, top, right, bottom = _get_window_rect(hwnd)
        w, h = right - left, bottom - top
        if w < 420 or h < 320:
            return None

        try:
            dpi_scale = _get_dpi_scale(hwnd)
            full_img = self._capture_window_pil(hwnd)
            if full_img is None:
                return None
            chat_left, header_bottom, input_top = self._detect_chat_layout(
                full_img, w, h, dpi_scale
            )
            rx1 = chat_left + 4
            ry1 = header_bottom
            rx2 = w - 12
            ry2 = input_top - 4
            if rx2 <= rx1 + 100 or ry2 <= ry1 + 60:
                return None
            return full_img.crop((rx1, ry1, rx2, ry2))
        except Exception as exc:
            logger.debug("PrintWindow 抓图失败，跳过本轮轮询: %s", exc)
        return None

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
            # 逐条返回，避免 /help 与 #agy 指令被拼在同一条字符串里导致前缀解析失败
            return filtered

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
            if w < 420 or h < 320:
                return False

            # 动态检测输入框区域中心，适配任意分辨率、DPI 与窗口拖拽大小
            dpi_scale = _get_dpi_scale(hwnd)
            full_img = None
            try:
                full_img = self._capture_window_pil(hwnd)
            except Exception:
                pass
            chat_left, _header_bottom, input_top = self._detect_chat_layout(
                full_img, w, h, dpi_scale
            )
            click_x = int(left + chat_left + (w - chat_left) * 0.45)
            click_y = int(top + input_top + (h - input_top) * 0.45)

            prev_clip = None
            try:
                prev_clip = pyperclip.paste()
            except Exception:
                pass

            try:
                self._record_sent_lines(content)
                _click_physical(click_x, click_y)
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
