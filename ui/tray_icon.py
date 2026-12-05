"""Windows 系统托盘：关闭窗口最小化到托盘、右键快捷菜单、状态图标与气泡通知。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QAction, QActionGroup, QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

if TYPE_CHECKING:
    from ui.controller import BridgeController
    from ui.main_window import MainWindow

STATE_COLORS = {
    "connected": "#07c160",
    "mock": "#f5a524",
    "connecting": "#3b82f6",
    "error": "#e5484d",
    "disconnected": "#9ca3af",
}

SESSION_ICONS = {"filehelper": "📁", "room": "👥", "friend": "👤", "official": "📢", "openim": "🏢"}


def make_app_icon(state: Optional[str] = None, size: int = 64) -> QIcon:
    """程序化绘制应用图标（绿色对话气泡 + A），state 不为空时右下角叠加状态圆点。"""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)

    bubble = QRectF(size * 0.05, size * 0.06, size * 0.88, size * 0.72)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#07c160"))
    p.drawRoundedRect(bubble, size * 0.2, size * 0.2)

    tail = QPainterPath()
    tail.moveTo(QPointF(size * 0.26, size * 0.74))
    tail.lineTo(QPointF(size * 0.20, size * 0.95))
    tail.lineTo(QPointF(size * 0.46, size * 0.76))
    tail.closeSubpath()
    p.drawPath(tail)

    font = QFont("Segoe UI")
    font.setBold(True)
    font.setPixelSize(int(size * 0.44))
    p.setFont(font)
    p.setPen(QColor("#ffffff"))
    p.drawText(bubble, int(Qt.AlignmentFlag.AlignCenter), "A")

    if state:
        dot = size * 0.34
        p.setBrush(QColor(STATE_COLORS.get(state, STATE_COLORS["disconnected"])))
        p.setPen(QPen(QColor("#ffffff"), max(2.0, size * 0.05)))
        p.drawEllipse(QRectF(size - dot - 1, size - dot - 1, dot, dot))

    p.end()
    return QIcon(pm)


class TrayIcon(QSystemTrayIcon):
    def __init__(self, controller: "BridgeController", window: "MainWindow") -> None:
        super().__init__(make_app_icon("disconnected"), window)
        self.controller = controller
        self.window = window
        self._last_status: dict[str, Any] = {}
        self._icon_state = ""
        self._profiles: list[dict[str, Any]] = []
        self._active_profile = ""

        self.menu = QMenu()
        self.menu.aboutToShow.connect(self._rebuild_menu)
        self.setContextMenu(self.menu)
        self.setToolTip("Agy WeChat Bridge")

        self.activated.connect(self._on_activated)
        controller.status_changed.connect(self._on_status)
        controller.profiles_changed.connect(self._on_profiles)
        controller.notify.connect(self._on_notify)
        window.minimized_to_tray.connect(self._on_minimized)

        profiles, active = controller.profiles()
        self._on_profiles(profiles, active)
        self._rebuild_menu()
        self.show()

    # ------------------------------------------------------------------
    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            if self.window.isVisible() and not self.window.isMinimized():
                self.window.hide()
            else:
                self.window.show_and_raise()

    def _on_profiles(self, profiles: list, active: str) -> None:
        self._profiles = list(profiles)
        self._active_profile = active

    def _on_status(self, st: dict[str, Any]) -> None:
        self._last_status = st
        state = st.get("state", "disconnected")
        if state != self._icon_state:
            self._icon_state = state
            self.setIcon(make_app_icon(state))
        who = st.get("self_name") or st.get("self_wxid") or "—"
        tip = (
            f"Agy WeChat Bridge\n"
            f"微信: {st.get('state_label', '')} · {who}\n"
            f"账号: {st.get('profile', {}).get('name', '')}\n"
            f"会话: {st.get('target_name', '')}"
        )
        self.setToolTip(tip)

    def _on_notify(self, level: str, title: str, message: str) -> None:
        if self.window.isVisible() and not self.window.isMinimized():
            return
        if level == "info" and title != "收到微信指令":
            return
        icon = {
            "error": QSystemTrayIcon.MessageIcon.Critical,
            "warning": QSystemTrayIcon.MessageIcon.Warning,
        }.get(level, QSystemTrayIcon.MessageIcon.Information)
        self.showMessage(title, message or title, icon, 4000)

    def _on_minimized(self) -> None:
        settings = self.controller.app_settings()
        if not settings.get("tray_notice_shown"):
            self.showMessage(
                "Agy WeChat Bridge 仍在后台运行",
                "窗口已最小化到系统托盘。双击托盘图标可重新打开，右键可快速连接或切换会话。",
                QSystemTrayIcon.MessageIcon.Information,
                5000,
            )
            self.controller.update_app_settings(tray_notice_shown=True)

    # ------------------------------------------------------------------
    def _rebuild_menu(self) -> None:
        menu = self.menu
        menu.clear()
        st = self._last_status or {}
        state = st.get("state", "disconnected")

        header = QAction(f"● 微信 {st.get('state_label', '未连接')}", menu)
        header.setEnabled(False)
        menu.addAction(header)
        target = QAction(f"   会话: {st.get('target_name', '文件传输助手')}", menu)
        target.setEnabled(False)
        menu.addAction(target)
        menu.addSeparator()

        show_action = QAction("显示主窗口", menu)
        show_action.triggered.connect(self.window.show_and_raise)
        menu.addAction(show_action)

        if state in ("connected", "mock"):
            conn = QAction("断开连接", menu)
        elif state == "connecting":
            conn = QAction("连接中…", menu)
            conn.setEnabled(False)
        else:
            conn = QAction("一键连接", menu)
        conn.triggered.connect(self.controller.toggle_connection)
        menu.addAction(conn)
        menu.addSeparator()

        # 账号切换
        profile_menu = menu.addMenu("切换账号")
        group = QActionGroup(profile_menu)
        group.setExclusive(True)
        for p in self._profiles:
            act = QAction(p.get("name", p.get("id")), profile_menu, checkable=True)
            act.setChecked(p.get("id") == self._active_profile)
            act.setEnabled(state != "connecting")
            pid = p.get("id")
            act.triggered.connect(lambda _=False, pid=pid: self._switch_profile(pid))
            group.addAction(act)
            profile_menu.addAction(act)

        # 会话切换（文件传输助手 + 最近会话）
        session_menu = menu.addMenu("切换会话")
        current = st.get("target_wxid", "filehelper")
        entries = [{"wxid": "filehelper", "name": "文件传输助手", "type": "filehelper"}]
        for r in st.get("recent_sessions") or []:
            if r.get("wxid") and r["wxid"] != "filehelper":
                entries.append(r)
        for e in entries:
            icon = SESSION_ICONS.get(e.get("type", "friend"), "👤")
            act = QAction(f"{icon} {e.get('name') or e['wxid']}", session_menu, checkable=True)
            act.setChecked(e["wxid"] == current)
            act.triggered.connect(
                lambda _=False, w=e["wxid"], n=e.get("name", ""): self.controller.switch_session(w, n)
            )
            session_menu.addAction(act)
        session_menu.addSeparator()
        more = QAction("更多会话…", session_menu)
        more.triggered.connect(self.window.show_and_raise)
        session_menu.addAction(more)

        menu.addSeparator()
        test = QAction("发送测试推送", menu)
        test.triggered.connect(self.controller.send_test_push)
        menu.addAction(test)
        menu.addSeparator()

        quit_action = QAction("退出", menu)
        quit_action.triggered.connect(self.window.force_quit)
        menu.addAction(quit_action)

    def _switch_profile(self, profile_id: Optional[str]) -> None:
        if profile_id and profile_id != self._active_profile:
            self.controller.switch_profile(profile_id)
