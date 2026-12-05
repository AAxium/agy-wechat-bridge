"""桌面客户端控制器：桥接 Qt 主线程与 Bridge 后台线程（AccessManager / BridgeServer）。

所有可能阻塞的操作（启动服务、连接微信、拉取联系人等）都在 QThreadPool 中执行，
结果通过 Qt 信号回到主线程，保证界面不卡顿。
"""

from __future__ import annotations

import logging
import traceback
from typing import Any, Callable, Optional

import httpx
from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Signal

logger = logging.getLogger("agy.ui.controller")


class _WorkerSignals(QObject):
    finished = Signal(object)
    failed = Signal(str)


class _Worker(QRunnable):
    def __init__(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.signals = _WorkerSignals()
        self.setAutoDelete(False)

    def run(self) -> None:
        try:
            result = self.fn(*self.args, **self.kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("后台任务异常:\n%s", traceback.format_exc())
            try:
                self.signals.failed.emit(str(exc) or exc.__class__.__name__)
            except RuntimeError:
                pass
            return
        try:
            self.signals.finished.emit(result)
        except RuntimeError:
            pass


class _LogEmitter(QObject):
    record = Signal(str, str)


class QtLogHandler(logging.Handler):
    """将 logging 记录转发为 Qt 信号（线程安全）。"""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.emitter = _LogEmitter()
        self.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.emitter.record.emit(record.levelname, self.format(record))
        except Exception:  # noqa: BLE001
            pass


class BridgeController(QObject):
    status_changed = Signal(dict)
    profiles_changed = Signal(list, str)
    sessions_loaded = Signal(list)
    task_event = Signal(str, dict)
    log_record = Signal(str, str)
    bridge_state = Signal(bool, str)
    connector_health = Signal(dict)
    busy_changed = Signal(bool, str)
    notify = Signal(str, str, str)  # level(info/success/warning/error), title, message

    _access_event = Signal(str, object)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        import bridge.main as bridge_main  # 延迟导入：此时日志已由 app.py 配置完成

        self._bm = bridge_main
        self._access = bridge_main.access_manager
        self._state_mgr = bridge_main.state_manager
        self._server = bridge_main.BridgeServer()

        self._pool = QThreadPool.globalInstance()
        self._workers: set[_Worker] = set()
        self._busy_count = 0
        self._health_inflight = False
        self._bridge_running = False
        self._shutting_down = False

        self._log_handler = QtLogHandler()
        self._log_handler.emitter.record.connect(lambda lvl, txt: self.log_record.emit(lvl, txt))
        logging.getLogger().addHandler(self._log_handler)

        self._access_event.connect(self._on_access_event)
        self._access.add_listener(self._forward_access_event)

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(2000)
        self._status_timer.timeout.connect(self._emit_status)

        self._health_timer = QTimer(self)
        self._health_timer.setInterval(5000)
        self._health_timer.timeout.connect(self.poll_connector)

    # ------------------------------------------------------------------
    # 通用
    # ------------------------------------------------------------------
    @property
    def bridge_url(self) -> str:
        return self._server.url

    @property
    def connector_url(self) -> str:
        return self._bm.CONNECTOR_BASE_URL

    @property
    def bridge_running(self) -> bool:
        return self._bridge_running

    def _run(
        self,
        fn: Callable[..., Any],
        *args: Any,
        on_done: Optional[Callable[[Any], None]] = None,
        busy_text: str = "",
        error_title: str = "操作失败",
        silent: bool = False,
        **kwargs: Any,
    ) -> None:
        worker = _Worker(fn, *args, **kwargs)
        self._workers.add(worker)
        if busy_text:
            self._set_busy(1, busy_text)

        def _finish() -> None:
            self._workers.discard(worker)
            if busy_text:
                self._set_busy(-1)

        def _done(result: Any) -> None:
            _finish()
            if on_done is not None and not self._shutting_down:
                on_done(result)

        def _fail(message: str) -> None:
            _finish()
            if not silent and not self._shutting_down:
                logger.error("%s: %s", error_title, message)
                self.notify.emit("error", error_title, message)

        worker.signals.finished.connect(_done)
        worker.signals.failed.connect(_fail)
        self._pool.start(worker)

    def _set_busy(self, delta: int, text: str = "") -> None:
        before = self._busy_count > 0
        self._busy_count = max(0, self._busy_count + delta)
        after = self._busy_count > 0
        if after != before or (after and text):
            self.busy_changed.emit(after, text if after else "")

    def _forward_access_event(self, event: str, data: dict[str, Any]) -> None:
        if self._shutting_down:
            return
        try:
            self._access_event.emit(event, dict(data or {}))
        except RuntimeError:
            pass

    def _on_access_event(self, event: str, data: Any) -> None:
        payload = data if isinstance(data, dict) else {}
        if event == "profiles_changed":
            self._emit_profiles()
        elif event in ("status", "adapter_state", "sessions_refreshed", "target_changed"):
            pass
        else:
            self.task_event.emit(event, payload)
            if event == "wechat_command":
                self.notify.emit("info", "收到微信指令", str(payload.get("text", ""))[:120])
        self._emit_status()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        st = self._access.status()
        task = self._state_mgr.get_current_task()
        st["task"] = task.to_dict() if task else None
        st["bridge_running"] = self._server.is_running
        return st

    def profiles(self) -> tuple[list[dict[str, Any]], str]:
        payload = self._access.profiles_payload()
        return payload["profiles"], payload["active_profile"]

    def app_settings(self) -> dict[str, Any]:
        settings = self._access.get_app_settings()
        settings["auto_connect"] = self._access.auto_connect
        return settings

    def update_app_settings(self, **kwargs: Any) -> None:
        self._access.update_app_settings(**kwargs)

    def set_auto_connect(self, enabled: bool) -> None:
        self._access.set_auto_connect(enabled)

    def _emit_status(self) -> None:
        if self._shutting_down:
            return
        try:
            self.status_changed.emit(self.status())
        except Exception:  # noqa: BLE001
            logger.debug("刷新状态失败:\n%s", traceback.format_exc())

    def _emit_profiles(self) -> None:
        profiles, active = self.profiles()
        self.profiles_changed.emit(profiles, active)

    # ------------------------------------------------------------------
    # Bridge 服务
    # ------------------------------------------------------------------
    def start(self) -> None:
        self._emit_profiles()
        self._emit_status()
        self._status_timer.start()
        self._health_timer.start()
        self.start_bridge()

    def start_bridge(self) -> None:
        self._run(self._server.start, on_done=self._on_bridge_started, busy_text="正在启动 Bridge 服务…")

    def restart_bridge(self) -> None:
        def _restart() -> tuple[bool, str]:
            self._server.stop()
            return self._server.start()

        self._run(_restart, on_done=self._on_bridge_started, busy_text="正在重启 Bridge 服务…")

    def _on_bridge_started(self, result: tuple[bool, str]) -> None:
        ok, message = result
        self._bridge_running = ok
        self.bridge_state.emit(ok, message)
        if ok:
            logger.info(message)
        else:
            logger.error(message)
            self.notify.emit("error", "Bridge 启动失败", message)
        self._emit_status()
        self.poll_connector()

    def poll_connector(self) -> None:
        if self._health_inflight or self._shutting_down:
            return
        self._health_inflight = True
        url = f"{self.connector_url}/health"

        def _check() -> dict[str, Any]:
            try:
                resp = httpx.get(url, timeout=1.5)
                resp.raise_for_status()
                return {"ok": True, **resp.json()}
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": str(exc)}

        def _done(result: dict[str, Any]) -> None:
            self._health_inflight = False
            self.connector_health.emit(result)

        # _check 内部已捕获全部异常，因此 on_done 一定会被调用并复位 inflight 标志
        self._run(_check, on_done=_done, silent=True)

    # ------------------------------------------------------------------
    # 接入管理操作
    # ------------------------------------------------------------------
    def toggle_connection(self) -> None:
        state = self._access.state.value
        if state in ("connected", "mock"):
            self.disconnect_wechat()
        elif state == "connecting":
            self.notify.emit("warning", "请稍候", "正在连接中…")
        else:
            self.connect_wechat()

    def connect_wechat(self, profile_id: Optional[str] = None) -> None:
        self._run(
            self._access.connect,
            profile_id,
            on_done=self._after_connect,
            busy_text="正在连接 PC 微信…（若卡住请确认电脑端微信已登录）",
            error_title="连接失败",
        )

    def _after_connect(self, st: dict[str, Any]) -> None:
        if st.get("state") in ("connected", "mock"):
            who = st.get("self_name") or st.get("self_wxid") or ""
            self.notify.emit("success", "连接成功", f"{st.get('state_label')} · {who}")
            self.refresh_sessions(refresh=True)
        else:
            self.notify.emit("error", "连接失败", st.get("last_error") or "未知错误")

    def disconnect_wechat(self) -> None:
        self._run(
            self._access.disconnect,
            on_done=lambda _st: self.notify.emit("info", "已断开", "已断开 PC 微信连接"),
            busy_text="正在断开连接…",
        )

    def switch_profile(self, profile_id: str) -> None:
        def _done(st: dict[str, Any]) -> None:
            self._emit_profiles()
            self.notify.emit("success", "账号已切换", st.get("profile", {}).get("name", profile_id))
            if st.get("state") in ("connected", "mock"):
                self.refresh_sessions(refresh=True)
            else:
                self.sessions_loaded.emit([])

        self._run(
            self._access.switch_profile,
            profile_id,
            on_done=_done,
            busy_text="正在切换账号…",
            error_title="切换账号失败",
        )

    def switch_session(self, wxid: str, name: str = "") -> None:
        self._run(
            self._access.switch_session,
            wxid,
            name,
            on_done=lambda st: self.notify.emit(
                "success", "会话已切换", f"{st.get('target_name')} ({st.get('target_wxid')})"
            ),
            error_title="切换会话失败",
        )

    def refresh_sessions(self, refresh: bool = True) -> None:
        self._run(
            self._access.list_sessions,
            refresh=refresh,
            include_official=False,
            on_done=lambda sessions: self.sessions_loaded.emit(list(sessions)),
            busy_text="正在加载会话列表…",
            error_title="加载会话失败",
        )

    def save_profile(self, data: dict[str, Any]) -> None:
        self._run(
            self._access.upsert_profile,
            data,
            on_done=lambda p: self.notify.emit("success", "已保存", f"账号配置「{p.get('name')}」已保存"),
            error_title="保存账号配置失败",
        )

    def delete_profile(self, profile_id: str) -> None:
        self._run(
            self._access.delete_profile,
            profile_id,
            on_done=lambda _p: self.notify.emit("info", "已删除", "账号配置已删除"),
            error_title="删除账号配置失败",
        )

    def send_test_push(self) -> None:
        req = self._bm.PushRequest(
            title="桌面端测试推送",
            message="这是一条来自 Agy WeChat Bridge 桌面客户端的测试消息，请回复序号验证双向链路。",
            status="waiting_input",
            options=["继续执行", "暂停任务", "查看详情"],
        )
        self._run(
            self._bm.push_message,
            req,
            on_done=lambda res: self.notify.emit("success", "测试推送已入队", f"任务 {res.get('task_id')}"),
            error_title="测试推送失败",
        )

    def simulate_reply(self, text: str) -> None:
        sender = self._access.adapter.target_wxid
        self._run(
            self._bm.handle_incoming_wechat_text,
            sender,
            text,
            on_done=lambda res: self.notify.emit(
                "info" if res.get("handled") else "warning",
                "模拟回复",
                f"action={res.get('action')} forwarded={res.get('forwarded', '-')}",
            ),
            error_title="模拟回复失败",
        )

    # ------------------------------------------------------------------
    # 退出
    # ------------------------------------------------------------------
    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        logger.info("正在退出桌面客户端…")
        self._status_timer.stop()
        self._health_timer.stop()
        self._access.remove_listener(self._forward_access_event)
        logging.getLogger().removeHandler(self._log_handler)
        try:
            self._server.stop()
        except Exception:  # noqa: BLE001
            logger.exception("停止 Bridge 服务失败")
        try:
            self._access.adapter.stop()
        except Exception:  # noqa: BLE001
            pass
        self._pool.waitForDone(2000)
