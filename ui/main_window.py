"""主窗口：状态栏、一键连接、账号 / 会话切换、当前任务与日志面板。"""

from __future__ import annotations

import time
from typing import Any, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent, QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QSystemTrayIcon,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ui import load_stylesheet
from ui.controller import BridgeController
from ui.tray_icon import SESSION_ICONS, make_app_icon

STATE_LEVEL = {
    "connected": "ok",
    "mock": "warn",
    "connecting": "busy",
    "error": "error",
    "disconnected": "idle",
}

TASK_STATUS_LABEL = {
    "idle": "💤 空闲",
    "running": "🚀 执行中",
    "waiting_input": "❓ 等待回复",
    "completed": "✅ 已完成",
    "failed": "❌ 失败",
    "cancelled": "🛑 已取消",
}

SESSION_FILTERS = [("全部", ""), ("好友", "friend"), ("群聊", "room")]


def _repolish(widget: QWidget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


def _card(title: str = "") -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("Card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(16, 14, 16, 16)
    layout.setSpacing(10)
    if title:
        label = QLabel(title)
        label.setObjectName("CardTitle")
        layout.addWidget(label)
    return frame, layout


def _field_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("FieldLabel")
    return label


# ----------------------------------------------------------------------
# 账号编辑对话框
# ----------------------------------------------------------------------
class ProfileDialog(QDialog):
    def __init__(self, parent: QWidget, profile: Optional[dict[str, Any]] = None) -> None:
        super().__init__(parent)
        self._profile = dict(profile or {})
        self.setWindowTitle("编辑账号配置" if profile else "新建账号配置")
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(10)

        self.ed_name = QLineEdit(self._profile.get("name", ""))
        self.ed_name.setPlaceholderText("例如：工作微信 / 小号")
        self.cmb_backend = QComboBox()
        self.cmb_backend.addItem("自动检测（微信 4.x UIA / 3.9 注入）", "auto")
        self.cmb_backend.addItem("微信 4.x（Weixin.exe · UI Automation）", "weixin4")
        self.cmb_backend.addItem("微信 3.9.x（WeChat.exe · WeChatFerry）", "wcferry")
        cur_backend = str(self._profile.get("backend") or "auto")
        idx = self.cmb_backend.findData(cur_backend)
        if idx >= 0:
            self.cmb_backend.setCurrentIndex(idx)
        self.ed_host = QLineEdit(self._profile.get("wcf_host", ""))
        self.ed_host.setPlaceholderText("留空 = 本机注入当前登录的 PC 微信")
        self.sp_port = QSpinBox()
        self.sp_port.setRange(1, 65535)
        self.sp_port.setValue(int(self._profile.get("wcf_port", 10086) or 10086))
        self.ed_target = QLineEdit(self._profile.get("target_wxid", "filehelper"))
        self.ed_target.setPlaceholderText("filehelper")
        self.ed_target_name = QLineEdit(self._profile.get("target_name", "文件传输助手"))
        self.cb_mock = QCheckBox("Mock 模式（不连接微信，仅用于联调）")
        self.cb_mock.setChecked(bool(self._profile.get("mock_mode", False)))
        self.cb_block = QCheckBox("连接时等待 PC 微信登录完成")
        self.cb_block.setChecked(bool(self._profile.get("block_until_login", True)))
        self.ed_note = QLineEdit(self._profile.get("note", ""))

        form.addRow("名称", self.ed_name)
        form.addRow("接入引擎", self.cmb_backend)
        form.addRow("RPC 地址", self.ed_host)
        form.addRow("RPC 端口", self.sp_port)
        form.addRow("默认会话 wxid", self.ed_target)
        form.addRow("会话显示名", self.ed_target_name)
        form.addRow("", self.cb_mock)
        form.addRow("", self.cb_block)
        form.addRow("备注", self.ed_note)
        layout.addLayout(form)

        hint = QLabel(
            "提示：WeChatFerry 每个实例占用 port 与 port+1 两个端口，"
            "多开 / 远程微信请为每个账号配置不同端口（如 10086、10088）。"
        )
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Save).setObjectName("Primary")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_accept(self) -> None:
        if not self.ed_name.text().strip():
            QMessageBox.warning(self, "提示", "请填写账号名称")
            return
        self.accept()

    def profile_data(self) -> dict[str, Any]:
        target = self.ed_target.text().strip() or "filehelper"
        return {
            "id": self._profile.get("id") or None,
            "name": self.ed_name.text().strip(),
            "backend": self.cmb_backend.currentData() or "auto",
            "wcf_host": self.ed_host.text().strip(),
            "wcf_port": self.sp_port.value(),
            "target_wxid": target,
            "target_name": self.ed_target_name.text().strip() or ("文件传输助手" if target == "filehelper" else target),
            "mock_mode": self.cb_mock.isChecked(),
            "block_until_login": self.cb_block.isChecked(),
            "note": self.ed_note.text().strip(),
        }


# ----------------------------------------------------------------------
# 主窗口
# ----------------------------------------------------------------------
class MainWindow(QMainWindow):
    minimized_to_tray = Signal()

    def __init__(self, controller: BridgeController) -> None:
        super().__init__()
        self.c = controller
        settings = controller.app_settings()
        self._theme = str(settings.get("theme", "dark"))
        self._minimize_to_tray = bool(settings.get("minimize_to_tray", True))
        self._force_quit = False
        self._sessions: list[dict[str, Any]] = []
        self._profiles: list[dict[str, Any]] = []
        self._active_profile = ""
        self._status: dict[str, Any] = {}
        self._last_state = ""
        self._busy = False

        self.setWindowTitle("Agy WeChat Bridge")
        self.setWindowIcon(make_app_icon())
        self.resize(1200, 780)
        self.setMinimumSize(980, 640)

        self._build_ui()
        self._wire_signals()
        self.apply_theme(self._theme, persist=False)

        self.cb_auto_connect.setChecked(bool(settings.get("auto_connect", False)))
        self.cb_tray.setChecked(self._minimize_to_tray)
        profiles, active = controller.profiles()
        self._on_profiles(profiles, active)
        self._on_status(controller.status())

    # ------------------------------------------------------------------
    # 构建界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        central = QWidget()
        central.setObjectName("Central")
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 16, 16, 10)
        root.setSpacing(12)
        root.addWidget(self._build_header())

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(12)
        splitter.addWidget(self._build_left_panel())
        splitter.addWidget(self._build_right_panel())
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([400, 800])
        root.addWidget(splitter, 1)

        self.setCentralWidget(central)
        self.statusBar().showMessage("就绪")

    def _build_header(self) -> QFrame:
        header = QFrame()
        header.setObjectName("Header")
        lay = QHBoxLayout(header)
        lay.setContentsMargins(18, 12, 14, 12)
        lay.setSpacing(10)

        icon = QLabel()
        icon.setPixmap(make_app_icon().pixmap(36, 36))
        lay.addWidget(icon)

        titles = QVBoxLayout()
        titles.setSpacing(0)
        title = QLabel("Agy WeChat Bridge")
        title.setObjectName("AppTitle")
        subtitle = QLabel("Antigravity × 微信 双向交互桌面端")
        subtitle.setObjectName("Subtitle")
        titles.addWidget(title)
        titles.addWidget(subtitle)
        lay.addLayout(titles)
        lay.addStretch(1)

        self.pill_wechat = self._make_pill("微信 · 未连接")
        self.pill_bridge = self._make_pill("Bridge :8080")
        self.pill_connector = self._make_pill("Connector :9001")
        for pill in (self.pill_wechat, self.pill_bridge, self.pill_connector):
            lay.addWidget(pill)

        self.btn_restart_bridge = QPushButton("重启 Bridge")
        self.btn_restart_bridge.setObjectName("Ghost")
        self.btn_restart_bridge.setToolTip("重新启动本地 :8080 Bridge 服务")
        self.btn_theme = QPushButton()
        self.btn_theme.setObjectName("Ghost")
        lay.addWidget(self.btn_restart_bridge)
        lay.addWidget(self.btn_theme)
        return header

    @staticmethod
    def _make_pill(text: str) -> QLabel:
        pill = QLabel(text)
        pill.setObjectName("Pill")
        pill.setProperty("level", "idle")
        return pill

    def _build_left_panel(self) -> QWidget:
        panel = QWidget()
        panel.setMinimumWidth(360)
        panel.setMaximumWidth(480)
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        # ---- 接入管理 ----
        access_card, a = _card("接入管理")
        row = QHBoxLayout()
        row.setSpacing(6)
        self.cmb_profile = QComboBox()
        self.cmb_profile.setMinimumWidth(160)
        self.btn_add_profile = QPushButton("新建")
        self.btn_edit_profile = QPushButton("编辑")
        self.btn_del_profile = QPushButton("删除")
        for b in (self.btn_add_profile, self.btn_edit_profile, self.btn_del_profile):
            b.setObjectName("Ghost")
        row.addWidget(self.cmb_profile, 1)
        row.addWidget(self.btn_add_profile)
        row.addWidget(self.btn_edit_profile)
        row.addWidget(self.btn_del_profile)
        a.addWidget(_field_label("账号 Profile"))
        a.addLayout(row)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        self.lbl_self = QLabel("—")
        self.lbl_endpoint = QLabel("—")
        self.lbl_target = QLabel("—")
        for lbl in (self.lbl_self, self.lbl_endpoint, self.lbl_target):
            lbl.setObjectName("ValueText")
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            lbl.setWordWrap(True)
        grid.addWidget(_field_label("当前微信"), 0, 0)
        grid.addWidget(self.lbl_self, 0, 1)
        grid.addWidget(_field_label("接入方式"), 1, 0)
        grid.addWidget(self.lbl_endpoint, 1, 1)
        grid.addWidget(_field_label("当前会话"), 2, 0)
        grid.addWidget(self.lbl_target, 2, 1)
        grid.setColumnStretch(1, 1)
        a.addLayout(grid)

        self.lbl_state_detail = QLabel("")
        self.lbl_state_detail.setObjectName("Muted")
        self.lbl_state_detail.setWordWrap(True)
        a.addWidget(self.lbl_state_detail)

        self.btn_connect = QPushButton("一键连接")
        self.btn_connect.setObjectName("Primary")
        self.btn_connect.setMinimumHeight(44)
        self.btn_connect.setCursor(Qt.CursorShape.PointingHandCursor)
        a.addWidget(self.btn_connect)

        opts = QHBoxLayout()
        self.cb_auto_connect = QCheckBox("启动时自动连接")
        self.cb_tray = QCheckBox("关闭时最小化到托盘")
        opts.addWidget(self.cb_auto_connect)
        opts.addStretch(1)
        opts.addWidget(self.cb_tray)
        a.addLayout(opts)
        lay.addWidget(access_card)

        # ---- 会话 ----
        session_card, s = _card("会话切换")
        srow = QHBoxLayout()
        srow.setSpacing(6)
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("搜索或直接输入好友/群名称后回车切换")
        self.ed_search.setClearButtonEnabled(True)
        self.cmb_session_type = QComboBox()
        for label, value in SESSION_FILTERS:
            self.cmb_session_type.addItem(label, value)
        self.btn_refresh_sessions = QPushButton("刷新")
        srow.addWidget(self.ed_search, 1)
        srow.addWidget(self.cmb_session_type)
        srow.addWidget(self.btn_refresh_sessions)
        s.addLayout(srow)

        self.list_sessions = QListWidget()
        self.list_sessions.setUniformItemSizes(True)
        s.addWidget(self.list_sessions, 1)

        self.lbl_session_count = QLabel("连接微信后点击「刷新」加载联系人")
        self.lbl_session_count.setObjectName("Muted")
        s.addWidget(self.lbl_session_count)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.btn_switch_session = QPushButton("切换到所选会话")
        self.btn_direct_session = QPushButton("按输入名称直达")
        self.btn_direct_session.setToolTip("微信 4.x 支持输入任意好友备注/群名，直接通过微信搜索切换")
        btn_row.addWidget(self.btn_switch_session, 1)
        btn_row.addWidget(self.btn_direct_session)
        s.addLayout(btn_row)
        lay.addWidget(session_card, 1)
        return panel

    def _build_right_panel(self) -> QWidget:
        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        # ---- 当前任务 ----
        task_card, t = _card("当前任务")
        self.lbl_task_title = QLabel("暂无任务")
        self.lbl_task_title.setObjectName("TaskTitle")
        self.lbl_task_meta = QLabel("Antigravity 调用 wechat_push_status / wechat_ask_decision 后将在此显示")
        self.lbl_task_meta.setObjectName("Muted")
        self.lbl_task_message = QLabel("")
        self.lbl_task_message.setWordWrap(True)
        self.lbl_task_message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl_task_options = QLabel("")
        self.lbl_task_options.setObjectName("TaskOptions")
        self.lbl_task_options.setWordWrap(True)
        self.lbl_task_options.hide()
        t.addWidget(self.lbl_task_title)
        t.addWidget(self.lbl_task_meta)
        t.addWidget(self.lbl_task_message)
        t.addWidget(self.lbl_task_options)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.btn_test_push = QPushButton("发送测试推送")
        self.ed_reply = QLineEdit()
        self.ed_reply.setPlaceholderText("模拟微信回复，例如 1 / 同意 / #agy 跑一下测试")
        self.btn_reply = QPushButton("模拟回复")
        actions.addWidget(self.btn_test_push)
        actions.addSpacing(8)
        actions.addWidget(self.ed_reply, 1)
        actions.addWidget(self.btn_reply)
        t.addLayout(actions)
        lay.addWidget(task_card)

        # ---- 日志 ----
        log_card, l = _card()
        l.setContentsMargins(12, 6, 12, 12)
        self.tabs = QTabWidget()
        self.txt_task_log = QPlainTextEdit()
        self.txt_task_log.setReadOnly(True)
        self.txt_task_log.setMaximumBlockCount(2000)
        self.txt_runtime_log = QPlainTextEdit()
        self.txt_runtime_log.setReadOnly(True)
        self.txt_runtime_log.setMaximumBlockCount(4000)
        mono = QFont("Consolas", 9)
        self.txt_task_log.setFont(mono)
        self.txt_runtime_log.setFont(mono)
        self.tabs.addTab(self.txt_task_log, "任务日志")
        self.tabs.addTab(self.txt_runtime_log, "运行日志")

        self.btn_clear_log = QPushButton("清空")
        self.btn_clear_log.setObjectName("Ghost")
        self.tabs.setCornerWidget(self.btn_clear_log, Qt.Corner.TopRightCorner)
        l.addWidget(self.tabs)
        lay.addWidget(log_card, 1)
        return panel

    # ------------------------------------------------------------------
    # 信号
    # ------------------------------------------------------------------
    def _wire_signals(self) -> None:
        c = self.c
        c.status_changed.connect(self._on_status)
        c.profiles_changed.connect(self._on_profiles)
        c.sessions_loaded.connect(self._on_sessions)
        c.task_event.connect(self._on_task_event)
        c.log_record.connect(self._on_log)
        c.bridge_state.connect(self._on_bridge_state)
        c.connector_health.connect(self._on_connector_health)
        c.busy_changed.connect(self._on_busy)
        c.notify.connect(self.show_notice)

        self.btn_connect.clicked.connect(c.toggle_connection)
        self.cmb_profile.activated.connect(self._on_profile_activated)
        self.btn_add_profile.clicked.connect(lambda: self._edit_profile(None))
        self.btn_edit_profile.clicked.connect(lambda: self._edit_profile(self._current_profile()))
        self.btn_del_profile.clicked.connect(self._delete_profile)
        self.cb_auto_connect.toggled.connect(c.set_auto_connect)
        self.cb_tray.toggled.connect(self._on_tray_toggled)

        self.ed_search.textChanged.connect(self._apply_session_filter)
        self.ed_search.returnPressed.connect(self._switch_direct_session)
        self.cmb_session_type.currentIndexChanged.connect(self._apply_session_filter)
        self.btn_refresh_sessions.clicked.connect(lambda: c.refresh_sessions(refresh=True))
        self.btn_switch_session.clicked.connect(self._switch_selected_session)
        self.btn_direct_session.clicked.connect(self._switch_direct_session)
        self.list_sessions.itemDoubleClicked.connect(lambda _item: self._switch_selected_session())

        self.btn_test_push.clicked.connect(c.send_test_push)
        self.btn_reply.clicked.connect(self._send_simulated_reply)
        self.ed_reply.returnPressed.connect(self._send_simulated_reply)
        self.btn_clear_log.clicked.connect(self._clear_current_log)
        self.btn_theme.clicked.connect(self._toggle_theme)
        self.btn_restart_bridge.clicked.connect(c.restart_bridge)

    # ------------------------------------------------------------------
    # 主题 / 窗口
    # ------------------------------------------------------------------
    def apply_theme(self, theme: str, persist: bool = True) -> None:
        self._theme = theme if theme in ("dark", "light") else "dark"
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(load_stylesheet(self._theme))
        self.btn_theme.setText("☀ 浅色" if self._theme == "dark" else "🌙 暗色")
        if persist:
            self.c.update_app_settings(theme=self._theme)

    def _toggle_theme(self) -> None:
        self.apply_theme("light" if self._theme == "dark" else "dark")

    def _on_tray_toggled(self, checked: bool) -> None:
        self._minimize_to_tray = checked
        self.c.update_app_settings(minimize_to_tray=checked)

    def show_and_raise(self) -> None:
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def force_quit(self) -> None:
        self._force_quit = True
        self.close()
        QApplication.quit()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if (
            not self._force_quit
            and self._minimize_to_tray
            and QSystemTrayIcon.isSystemTrayAvailable()
        ):
            event.ignore()
            self.hide()
            self.minimized_to_tray.emit()
            return
        event.accept()
        if not self._force_quit:
            self._force_quit = True
            QApplication.quit()

    def show_notice(self, level: str, title: str, message: str) -> None:
        prefix = {"success": "✅", "error": "❌", "warning": "⚠️"}.get(level, "ℹ️")
        self.statusBar().showMessage(f"{prefix} {title}：{message}", 8000)
        if level == "error" and self.isVisible() and not self.isMinimized():
            QMessageBox.warning(self, title, message)

    # ------------------------------------------------------------------
    # 状态更新
    # ------------------------------------------------------------------
    def _set_pill(self, pill: QLabel, text: str, level: str) -> None:
        pill.setText(text)
        if pill.property("level") != level:
            pill.setProperty("level", level)
            _repolish(pill)

    def _on_status(self, st: dict[str, Any]) -> None:
        self._status = st
        state = st.get("state", "disconnected")
        self._set_pill(self.pill_wechat, f"微信 · {st.get('state_label', '')}", STATE_LEVEL.get(state, "idle"))

        name = st.get("self_name") or ""
        wxid = st.get("self_wxid") or ""
        self.lbl_self.setText(f"{name} ({wxid})" if wxid else "—")
        self.lbl_endpoint.setText(st.get("endpoint", "—"))
        self.lbl_target.setText(f"{st.get('target_name', '')}  ·  {st.get('target_wxid', '')}")

        if state == "error" and st.get("last_error"):
            self.lbl_state_detail.setObjectName("ErrorText")
            self.lbl_state_detail.setText(st["last_error"])
        else:
            self.lbl_state_detail.setObjectName("Muted")
            self.lbl_state_detail.setText(st.get("last_message", ""))
        _repolish(self.lbl_state_detail)

        self._update_connect_button(state)
        self._update_task(st.get("task"))

        if state in ("connected", "mock") and self._last_state not in ("connected", "mock") and not self._sessions:
            self.c.refresh_sessions(refresh=False)
        if state != self._last_state and self._last_state:
            self._append_task_line(f"🔌 连接状态: {st.get('state_label', state)}")
        self._last_state = state

        if self._sessions:
            self._highlight_current_session()

    def _update_connect_button(self, state: str) -> None:
        btn = self.btn_connect
        if state in ("connected", "mock"):
            text, name, enabled = "断开连接", "Danger", True
        elif state == "connecting":
            text, name, enabled = "连接中…", "Primary", False
        else:
            text, name, enabled = ("重新连接" if state == "error" else "一键连接"), "Primary", True
        btn.setText(text)
        btn.setEnabled(enabled and not self._busy)
        if btn.objectName() != name:
            btn.setObjectName(name)
            _repolish(btn)
        self.cmb_profile.setEnabled(state != "connecting" and not self._busy)

    def _update_task(self, task: Optional[dict[str, Any]]) -> None:
        if not task:
            self.lbl_task_title.setText("暂无任务")
            self.lbl_task_message.setText("")
            self.lbl_task_options.hide()
            return
        self.lbl_task_title.setText(task.get("title", ""))
        status = TASK_STATUS_LABEL.get(task.get("status", ""), task.get("status", ""))
        updated = time.strftime("%H:%M:%S", time.localtime(task.get("updated_at", time.time())))
        self.lbl_task_meta.setText(f"{status}   ·   ID {task.get('task_id', '')}   ·   更新于 {updated}")
        self.lbl_task_message.setText(task.get("message", ""))
        options = task.get("options") or []
        if options and task.get("status") == "waiting_input":
            lines = [f"[{o.get('key')}] {o.get('label')}" for o in options]
            self.lbl_task_options.setText("待选选项：\n" + "\n".join(lines))
            self.lbl_task_options.show()
        else:
            reply = task.get("last_reply") or {}
            if reply:
                self.lbl_task_options.setText(f"最近回复：{reply.get('action')} · {reply.get('text', '')}")
                self.lbl_task_options.show()
            else:
                self.lbl_task_options.hide()

    def _on_bridge_state(self, running: bool, message: str) -> None:
        self._set_pill(
            self.pill_bridge,
            f"Bridge :{self.c.bridge_url.rsplit(':', 1)[-1]} · {'运行中' if running else '未运行'}",
            "ok" if running else "error",
        )
        self.pill_bridge.setToolTip(message)

    def _on_connector_health(self, health: dict[str, Any]) -> None:
        port = self.c.connector_url.rsplit(":", 1)[-1]
        if health.get("ok"):
            waiters = health.get("active_waiters", 0)
            text = f"Connector :{port} · 在线" + (f" · 等待回复 {waiters}" if waiters else "")
            self._set_pill(self.pill_connector, text, "ok")
            self.pill_connector.setToolTip(
                f"待消费指令: {health.get('pending_commands', 0)}\nUI 注入: {health.get('ui_inject_enabled')}"
            )
        else:
            self._set_pill(self.pill_connector, f"Connector :{port} · 离线", "warn")
            self.pill_connector.setToolTip(
                "Antigravity 尚未加载 agy-wechat-bridge MCP 插件，或 Connector 未启动。\n"
                f"{health.get('error', '')}"
            )

    def _on_busy(self, busy: bool, text: str) -> None:
        self._busy = busy
        if busy and text:
            self.statusBar().showMessage(f"⏳ {text}")
        elif not busy:
            self.statusBar().showMessage("就绪", 3000)
        self._update_connect_button(self._status.get("state", "disconnected"))

    # ------------------------------------------------------------------
    # Profile
    # ------------------------------------------------------------------
    def _on_profiles(self, profiles: list, active: str) -> None:
        self._profiles = list(profiles)
        self._active_profile = active
        self.cmb_profile.blockSignals(True)
        self.cmb_profile.clear()
        for p in self._profiles:
            suffix = "  [Mock]" if p.get("mock_mode") else ""
            self.cmb_profile.addItem(f"{p.get('name')}{suffix}", p.get("id"))
            if p.get("id") == active:
                self.cmb_profile.setCurrentIndex(self.cmb_profile.count() - 1)
        self.cmb_profile.blockSignals(False)
        self.btn_del_profile.setEnabled(len(self._profiles) > 1)

    def _current_profile(self) -> Optional[dict[str, Any]]:
        for p in self._profiles:
            if p.get("id") == self._active_profile:
                return p
        return None

    def _on_profile_activated(self, index: int) -> None:
        pid = self.cmb_profile.itemData(index)
        if pid and pid != self._active_profile:
            self._sessions = []
            self.list_sessions.clear()
            self.c.switch_profile(pid)

    def _edit_profile(self, profile: Optional[dict[str, Any]]) -> None:
        dialog = ProfileDialog(self, profile)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.c.save_profile(dialog.profile_data())

    def _delete_profile(self) -> None:
        profile = self._current_profile()
        if not profile:
            return
        answer = QMessageBox.question(self, "删除账号配置", f"确定删除账号配置「{profile.get('name')}」吗？")
        if answer == QMessageBox.StandardButton.Yes:
            self.c.delete_profile(profile["id"])

    # ------------------------------------------------------------------
    # 会话
    # ------------------------------------------------------------------
    def _on_sessions(self, sessions: list) -> None:
        self._sessions = list(sessions)
        self._apply_session_filter()

    def _apply_session_filter(self, *_args: Any) -> None:
        keyword = self.ed_search.text().strip().lower()
        stype = self.cmb_session_type.currentData() or ""
        current = self._status.get("target_wxid", "")
        self.list_sessions.clear()
        shown = 0
        for s in self._sessions:
            if stype and s["type"] not in (stype, "filehelper"):
                continue
            if keyword and keyword not in s["display"].lower() and keyword not in s["wxid"].lower() and keyword not in s.get("name", "").lower():
                continue
            icon = SESSION_ICONS.get(s["type"], "👤")
            mark = "  ✓" if s["wxid"] == current else ""
            item = QListWidgetItem(f"{icon}  {s['display']}{mark}")
            item.setToolTip(f"{s['display']}\nwxid: {s['wxid']}\n昵称: {s.get('name', '')}")
            item.setData(Qt.ItemDataRole.UserRole, s)
            if s["wxid"] == current:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            self.list_sessions.addItem(item)
            shown += 1
        total = len(self._sessions)
        self.lbl_session_count.setText(
            f"共 {total} 个会话，当前显示 {shown} 个（双击切换）" if total else "连接微信后点击「刷新」加载联系人"
        )

    def _highlight_current_session(self) -> None:
        current = self._status.get("target_wxid", "")
        for i in range(self.list_sessions.count()):
            item = self.list_sessions.item(i)
            s = item.data(Qt.ItemDataRole.UserRole) or {}
            is_current = s.get("wxid") == current
            icon = SESSION_ICONS.get(s.get("type", "friend"), "👤")
            text = f"{icon}  {s.get('display', '')}{'  ✓' if is_current else ''}"
            if item.text() != text:
                item.setText(text)
                font = item.font()
                font.setBold(is_current)
                item.setFont(font)

    def _switch_selected_session(self) -> None:
        item = self.list_sessions.currentItem()
        if item is None:
            if self.ed_search.text().strip():
                self._switch_direct_session()
                return
            self.show_notice("warning", "提示", "请先在列表中选择一个会话，或在上方输入好友/群名称")
            return
        s = item.data(Qt.ItemDataRole.UserRole) or {}
        if s.get("wxid"):
            self.c.switch_session(s["wxid"], s.get("display", ""))

    def _switch_direct_session(self) -> None:
        name = self.ed_search.text().strip()
        if not name:
            self.show_notice("warning", "提示", "请先在搜索框输入好友昵称、备注或群名称")
            return
        wxid = "filehelper" if name in ("文件传输助手", "filehelper") else name
        self.c.switch_session(wxid, name)

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------
    def _append_task_line(self, text: str) -> None:
        self.txt_task_log.appendPlainText(f"{time.strftime('%H:%M:%S')}  {text}")

    def _on_task_event(self, event: str, data: dict[str, Any]) -> None:
        if event == "message_received":
            line = f"⬅ 微信 [{data.get('sender')}]: {data.get('content', '')}"
        elif event == "message_sent":
            first = str(data.get("content", "")).splitlines()[0] if data.get("content") else ""
            mode = data.get("mode")
            tag = "" if mode == "wechat" else f" ({'Mock' if mode == 'mock' else '未连接'})"
            line = f"➡ 发送至 [{data.get('receiver')}]{tag}: {first[:120]}"
        elif event == "wechat_command":
            ok = "✅ 已转发" if data.get("forwarded") else "⚠️ 转发失败"
            line = f"⚙ 指令 {data.get('action')}: {data.get('text', '')}  → Connector {ok}"
        elif event == "task_push":
            line = f"📤 推送任务 [{data.get('status')}] {data.get('title')} ({data.get('task_id')})"
        elif event == "session_changed":
            line = f"🔀 当前会话切换为 {data.get('name')} ({data.get('wxid')})"
        else:
            line = f"• {event}: {data}"
        self._append_task_line(line)

    def _on_log(self, level: str, text: str) -> None:
        self.txt_runtime_log.appendPlainText(text)

    def _clear_current_log(self) -> None:
        widget = self.tabs.currentWidget()
        if isinstance(widget, QPlainTextEdit):
            widget.clear()

    def _send_simulated_reply(self) -> None:
        text = self.ed_reply.text().strip()
        if not text:
            return
        self.c.simulate_reply(text)
        self.ed_reply.clear()
