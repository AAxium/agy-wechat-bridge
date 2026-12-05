"""Agy WeChat Bridge 桌面客户端主入口。

启动 PySide6 主窗口 + 系统托盘，并在后台线程拉起 WeChat Bridge (:8080)。
Agy Connector (:9001) 仍由 Antigravity 通过 MCP stdio 方式启动，HTTP 协议保持不变。

用法:
    python app.py               # 正常启动
    python app.py --minimized   # 启动后直接最小化到托盘
    pythonw app.py              # 无控制台窗口启动（见 start_app.bat）
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

APP_ID = "Agy.WeChatBridge.Desktop"
SINGLE_INSTANCE_KEY = "agy-wechat-bridge-desktop"


def _ensure_std_streams() -> bool:
    """pythonw / PyInstaller --windowed 下 sys.stdout/stderr 为 None，需替换避免第三方库写入崩溃。"""
    has_console = sys.stderr is not None
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    return has_console


def _setup_logging(level_name: str, has_console: bool) -> str:
    from bridge.access_manager import get_app_root

    log_dir = get_app_root() / "logs"
    handlers: list[logging.Handler] = []
    log_file = ""
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = str(log_dir / "app.log")
        handlers.append(RotatingFileHandler(log_file, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"))
    except OSError:
        pass
    if has_console:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=getattr(logging, level_name.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers or [logging.NullHandler()],
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return log_file


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    has_console = _ensure_std_streams()

    parser = argparse.ArgumentParser(description="Agy WeChat Bridge Desktop")
    parser.add_argument("--minimized", action="store_true", help="启动后最小化到系统托盘")
    args, qt_args = parser.parse_known_args()

    from bridge.access_manager import load_config

    config = load_config()
    log_file = _setup_logging(str(config.get("log_level", "INFO")), has_console)
    logger = logging.getLogger("agy.app")
    logger.info("Agy WeChat Bridge 桌面客户端启动中…（日志文件: %s）", log_file or "无")

    _set_windows_app_id()

    from PySide6.QtCore import QCoreApplication
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
    from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

    QCoreApplication.setOrganizationName("Agy")
    QCoreApplication.setApplicationName("Agy WeChat Bridge")
    app = QApplication([sys.argv[0], *qt_args])
    app.setQuitOnLastWindowClosed(False)

    # ---- 单实例：已有实例时唤起其窗口后退出 ----
    probe = QLocalSocket()
    probe.connectToServer(SINGLE_INSTANCE_KEY)
    if probe.waitForConnected(300):
        probe.write(b"show")
        probe.flush()
        probe.waitForBytesWritten(300)
        probe.disconnectFromServer()
        logger.info("检测到已有实例在运行，已唤起其主窗口。")
        return 0
    QLocalServer.removeServer(SINGLE_INSTANCE_KEY)
    instance_server = QLocalServer()
    instance_server.listen(SINGLE_INSTANCE_KEY)

    from ui.controller import BridgeController
    from ui.main_window import MainWindow
    from ui.tray_icon import TrayIcon, make_app_icon

    app.setWindowIcon(make_app_icon())

    try:
        controller = BridgeController()
    except Exception as exc:  # noqa: BLE001
        logger.exception("初始化 Bridge 失败")
        QMessageBox.critical(None, "启动失败", f"初始化 Bridge 失败：\n{exc}")
        return 1

    window = MainWindow(controller)
    tray = None
    if QSystemTrayIcon.isSystemTrayAvailable():
        tray = TrayIcon(controller, window)
    else:
        logger.warning("当前系统不支持托盘图标，关闭窗口将直接退出。")

    def _on_new_instance() -> None:
        conn = instance_server.nextPendingConnection()
        if conn is not None:
            conn.readyRead.connect(conn.readAll)
            conn.disconnected.connect(conn.deleteLater)
        window.show_and_raise()

    instance_server.newConnection.connect(_on_new_instance)
    app.aboutToQuit.connect(controller.shutdown)

    start_minimized = args.minimized or bool(controller.app_settings().get("start_minimized", False))
    if start_minimized and tray is not None:
        logger.info("已最小化到系统托盘启动。")
    else:
        window.show()

    controller.start()
    exit_code = app.exec()
    instance_server.close()
    logger.info("桌面客户端已退出 (code=%s)。", exit_code)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
