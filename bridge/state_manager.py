"""任务状态机与微信文本指令解析模块。"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Optional


class TaskStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    WAITING_INPUT = "waiting_input"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class CommandAction(str, Enum):
    IGNORE = "ignore"
    QUERY_STATUS = "query_status"
    HELP = "help"
    SELECT_OPTION = "select_option"
    APPROVE = "approve"
    REJECT = "reject"
    CANCEL = "cancel"
    CUSTOM_INSTRUCTION = "custom_instruction"
    NEW_INSTRUCTION = "new_instruction"


@dataclass
class TaskOption:
    key: str
    label: str
    value: Optional[str] = None

    def resolved_text(self) -> str:
        return self.value if self.value else self.label


@dataclass
class TaskRecord:
    task_id: str
    title: str
    message: str
    status: TaskStatus = TaskStatus.RUNNING
    options: list[TaskOption] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_reply: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "message": self.message,
            "status": self.status.value,
            "options": [asdict(opt) for opt in self.options],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_reply": self.last_reply,
        }


@dataclass
class ParsedCommand:
    action: CommandAction
    raw_text: str
    text: str = ""
    task_id: Optional[str] = None
    selected_option: Optional[dict[str, Any]] = None

    def to_payload(self, sender: str = "filehelper") -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "action": self.action.value,
            "text": self.text,
            "raw_text": self.raw_text,
            "selected_option": self.selected_option,
            "sender": sender,
            "timestamp": time.time(),
        }


STATUS_EMOJI: dict[TaskStatus, str] = {
    TaskStatus.IDLE: "💤",
    TaskStatus.RUNNING: "🚀",
    TaskStatus.WAITING_INPUT: "❓",
    TaskStatus.COMPLETED: "✅",
    TaskStatus.FAILED: "❌",
    TaskStatus.CANCELLED: "🛑",
}

APPROVE_WORDS = {"y", "yes", "ok", "同意", "确认", "继续", "通过", "好", "好的"}
REJECT_WORDS = {"n", "no", "拒绝", "不同意", "否"}
CANCEL_WORDS = {"/cancel", "cancel", "取消", "停止", "终止"}
STATUS_WORDS = {"/status", "status", "状态", "进度"}
HELP_WORDS = {"/help", "help", "帮助", "?"}


class StateManager:
    """线程安全的任务状态机与指令解析器。"""

    def __init__(
        self,
        require_prefix_when_idle: bool = True,
        idle_prefixes: Optional[list[str]] = None,
        max_history: int = 30,
    ) -> None:
        self._lock = threading.RLock()
        self._current_task: Optional[TaskRecord] = None
        self._history: deque[TaskRecord] = deque(maxlen=max_history)
        self._pending_replies: deque[dict[str, Any]] = deque(maxlen=100)
        self._require_prefix_when_idle = require_prefix_when_idle
        self._idle_prefixes = [
            p.lower() for p in (idle_prefixes or ["#agy", "agy:", "/run", "/cmd"])
        ]

    @staticmethod
    def _normalize_options(raw_options: Optional[list[Any]]) -> list[TaskOption]:
        if not raw_options:
            return []
        result: list[TaskOption] = []
        for idx, item in enumerate(raw_options, start=1):
            if isinstance(item, TaskOption):
                result.append(item)
            elif isinstance(item, dict):
                key = str(item.get("key") or idx).strip()
                label = str(item.get("label") or item.get("value") or key).strip()
                value = item.get("value")
                result.append(
                    TaskOption(
                        key=key,
                        label=label,
                        value=str(value) if value is not None else None,
                    )
                )
            else:
                text = str(item).strip()
                result.append(TaskOption(key=str(idx), label=text, value=text))
        return result

    def update_task(
        self,
        title: str,
        message: str,
        status: str = "running",
        options: Optional[list[Any]] = None,
        task_id: Optional[str] = None,
    ) -> TaskRecord:
        """创建或更新当前任务状态。"""
        with self._lock:
            try:
                parsed_status = TaskStatus(status.lower())
            except ValueError:
                parsed_status = TaskStatus.RUNNING

            normalized_options = self._normalize_options(options)
            if normalized_options and parsed_status == TaskStatus.RUNNING:
                parsed_status = TaskStatus.WAITING_INPUT

            now = time.time()
            resolved_id = (task_id or "").strip()
            if not resolved_id:
                if (
                    self._current_task
                    and self._current_task.status
                    in {TaskStatus.RUNNING, TaskStatus.WAITING_INPUT}
                ):
                    resolved_id = self._current_task.task_id
                else:
                    resolved_id = f"task-{uuid.uuid4().hex[:8]}"

            if self._current_task and self._current_task.task_id == resolved_id:
                record = self._current_task
                record.title = title or record.title
                record.message = message
                record.status = parsed_status
                record.options = normalized_options
                record.updated_at = now
            else:
                if self._current_task is not None:
                    self._history.appendleft(self._current_task)
                record = TaskRecord(
                    task_id=resolved_id,
                    title=title or "Antigravity 任务",
                    message=message,
                    status=parsed_status,
                    options=normalized_options,
                    created_at=now,
                    updated_at=now,
                )
                self._current_task = record

            return record

    def get_current_task(self) -> Optional[TaskRecord]:
        with self._lock:
            return self._current_task

    def get_state_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "current_task": (
                    self._current_task.to_dict() if self._current_task else None
                ),
                "history_count": len(self._history),
                "history": [t.to_dict() for t in list(self._history)[:10]],
                "pending_replies_count": len(self._pending_replies),
            }

    def record_reply(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self._pending_replies.append(payload)
            if self._current_task and (
                not payload.get("task_id")
                or payload.get("task_id") == self._current_task.task_id
            ):
                self._current_task.last_reply = payload
                self._current_task.updated_at = time.time()
                action = payload.get("action")
                if action == CommandAction.CANCEL.value:
                    self._current_task.status = TaskStatus.CANCELLED
                elif self._current_task.status == TaskStatus.WAITING_INPUT:
                    self._current_task.status = TaskStatus.RUNNING

    def drain_pending_replies(self) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._pending_replies)
            self._pending_replies.clear()
            return items

    def parse_wechat_command(self, raw_text: str) -> ParsedCommand:
        """根据当前状态解析来自微信的文本指令。"""
        text = (raw_text or "").strip()
        if not text:
            return ParsedCommand(action=CommandAction.IGNORE, raw_text=raw_text)

        lower = text.lower()
        with self._lock:
            task = self._current_task
            task_id = task.task_id if task else None

            # 1. 全局查询指令（任何状态均可响应）
            if lower in STATUS_WORDS:
                return ParsedCommand(
                    action=CommandAction.QUERY_STATUS,
                    raw_text=text,
                    text=text,
                    task_id=task_id,
                )
            if lower in HELP_WORDS:
                return ParsedCommand(
                    action=CommandAction.HELP,
                    raw_text=text,
                    text=text,
                    task_id=task_id,
                )

            # 2. 显式指令前缀（/cmd, /run, #agy, agy: 等）
            for prefix in self._idle_prefixes:
                if lower.startswith(prefix):
                    body = text[len(prefix) :].strip()
                    if not body:
                        return ParsedCommand(
                            action=CommandAction.IGNORE, raw_text=text
                        )
                    action = (
                        CommandAction.CUSTOM_INSTRUCTION
                        if task and task.status == TaskStatus.WAITING_INPUT
                        else CommandAction.NEW_INSTRUCTION
                    )
                    return ParsedCommand(
                        action=action,
                        raw_text=text,
                        text=body,
                        task_id=task_id,
                    )

            # 3. 处于 WAITING_INPUT 状态：优先匹配选项与快捷确认词，其余文本直接作为回复
            if task and task.status == TaskStatus.WAITING_INPUT:
                if lower in CANCEL_WORDS:
                    return ParsedCommand(
                        action=CommandAction.CANCEL,
                        raw_text=text,
                        text="取消当前任务",
                        task_id=task_id,
                    )

                # 精确匹配选项 key 或序号（支持 "1" / "1." / "A" / "a"）
                cleaned_key = lower.rstrip(".、:：)）")
                for opt in task.options:
                    if cleaned_key == opt.key.lower():
                        return ParsedCommand(
                            action=CommandAction.SELECT_OPTION,
                            raw_text=text,
                            text=opt.resolved_text(),
                            task_id=task_id,
                            selected_option=asdict(opt),
                        )

                if lower in APPROVE_WORDS:
                    return ParsedCommand(
                        action=CommandAction.APPROVE,
                        raw_text=text,
                        text="确认继续",
                        task_id=task_id,
                    )

                if lower in REJECT_WORDS:
                    return ParsedCommand(
                        action=CommandAction.REJECT,
                        raw_text=text,
                        text="拒绝/暂不执行",
                        task_id=task_id,
                    )

                return ParsedCommand(
                    action=CommandAction.CUSTOM_INSTRUCTION,
                    raw_text=text,
                    text=text,
                    task_id=task_id,
                )

            # 4. 处于 RUNNING 状态：允许取消或追发补充指令
            if task and task.status == TaskStatus.RUNNING:
                if lower in CANCEL_WORDS:
                    return ParsedCommand(
                        action=CommandAction.CANCEL,
                        raw_text=text,
                        text="取消当前任务",
                        task_id=task_id,
                    )

            # 5. 空闲或已结束状态：若要求前缀，则忽略普通文件传输助手备忘消息
            if self._require_prefix_when_idle:
                return ParsedCommand(action=CommandAction.IGNORE, raw_text=text)

            return ParsedCommand(
                action=CommandAction.NEW_INSTRUCTION,
                raw_text=text,
                text=text,
                task_id=task_id,
            )

    def format_push_message(self, task: TaskRecord) -> str:
        """格式化推送给微信的任务消息。"""
        emoji = STATUS_EMOJI.get(task.status, "📌")
        lines = [
            f"🤖 [Agy] {emoji} {task.title}",
            f"状态: {task.status.value} | ID: {task.task_id}",
            "--------------------",
            task.message.strip(),
        ]
        if task.options:
            lines.append("")
            lines.append("请选择回复序号（或直接回复自定义指令）：")
            for opt in task.options:
                lines.append(f"  [{opt.key}] {opt.label}")
        elif task.status == TaskStatus.WAITING_INPUT:
            lines.append("")
            lines.append("💬 请直接回复确认（如 同意/拒绝）或输入具体指令。")
        return "\n".join(lines)

    def format_status_message(self) -> str:
        with self._lock:
            if not self._current_task:
                return (
                    "🤖 [Agy] 当前暂无活跃任务。\n"
                    "发送 #agy <指令> 可直接向 Antigravity 下发新任务。"
                )
            t = self._current_task
            emoji = STATUS_EMOJI.get(t.status, "📌")
            lines = [
                f"🤖 [Agy] 当前任务状态 {emoji}",
                f"标题: {t.title}",
                f"ID: {t.task_id}",
                f"状态: {t.status.value}",
                f"摘要: {t.message[:200]}",
            ]
            if t.options and t.status == TaskStatus.WAITING_INPUT:
                lines.append("待选选项:")
                for opt in t.options:
                    lines.append(f"  [{opt.key}] {opt.label}")
            return "\n".join(lines)

    def format_help_message(self) -> str:
        prefixes = " / ".join(self._idle_prefixes)
        return (
            "🤖 [Agy] 微信指令帮助\n"
            "--------------------\n"
            "• 等待回复时：直接回复选项序号（如 1、2）、同意/拒绝，或任意文本\n"
            f"• 空闲时发新指令：以 {prefixes} 开头\n"
            "• 查询当前状态：回复 /status 或 状态\n"
            "• 取消当前任务：回复 /cancel 或 取消\n"
            "• 查看帮助：回复 /help 或 帮助"
        )
