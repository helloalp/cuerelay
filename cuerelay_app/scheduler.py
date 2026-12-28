# -*- coding: utf-8 -*-
"""调度引擎。

同一时刻只允许一个任务真正驱动鼠标键盘，避免两个任务同时抢占目标窗口。
调度线程只读取轻量索引，不会为了判断是否到期而深拷贝全部任务内容。
"""

from __future__ import annotations

import datetime as _dt
import threading
import time
from typing import Any, Callable, Optional

from . import config, store as store_module
from .automation import Runner
from .config import friendly_error, iso_datetime, now_local, parse_datetime
from .store import TaskStore


class Scheduler:
    def __init__(self, store: TaskStore, emit: Callable[[str, Any], None], exclude_hwnd: int = 0) -> None:
        self.store = store
        self.emit = emit
        self.exclude_hwnd = int(exclude_hwnd or 0)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._running: set[str] = set()
        self._running_lock = threading.Lock()
        self._window_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        # 暂停只影响"按时间自己触发"，手动执行和界面上的按钮照常。
        self._paused = False

    # -- 生命周期 ------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="cuerelay-scheduler", daemon=True)
        self._thread.start()
        self.emit("log", ("info", "调度引擎已启动。"))

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def is_busy(self) -> bool:
        with self._running_lock:
            return bool(self._running)

    def is_paused(self) -> bool:
        return bool(self._paused)

    def set_paused(self, paused: bool) -> None:
        """暂停/恢复按时间触发的任务。

        暂停期间到点的任务不会补跑：恢复后它们已经超出「补执行窗口」，
        按错过执行处理——否则暂停一整夜、恢复瞬间会一口气全发出去。
        """

        self._paused = bool(paused)
        self._wake.set()

    def _catch_up(self) -> int:
        try:
            return max(0, int(self.store.setting("catch_up_seconds", config.SCHEDULE_CATCH_UP_SECONDS)))
        except (TypeError, ValueError):
            return config.SCHEDULE_CATCH_UP_SECONDS

    # -- 触发 ----------------------------------------------------------

    def trigger(self, task_id: str, reason: str = "manual", attempt: int = 0,
                expected: Optional[dict[str, Any]] = None) -> bool:
        with self._running_lock:
            if task_id in self._running:
                return False
            self._running.add(task_id)
        threading.Thread(
            target=self._execute,
            args=(task_id, reason, attempt, expected),
            name=f"cuerelay-run-{task_id}",
            daemon=True,
        ).start()
        return True

    def run_exclusive(self, work: Callable[[], Any], label: str = "操作") -> bool:
        """在窗口锁里跑一段会驱动鼠标键盘的动作。

        界面上的按钮（切对话、停止生成、清空输入、快速发送）都从这里进，
        和定时任务共用同一把锁，不会出现两个动作同时点同一个窗口。
        """

        threading.Thread(
            target=self._run_exclusive,
            args=(work, label),
            name="cuerelay-action",
            daemon=True,
        ).start()
        return True

    def _run_exclusive(self, work: Callable[[], Any], label: str) -> None:
        if not self._window_lock.acquire(timeout=180):
            self.emit("log", ("error", f"{label}：另一个任务正在执行，已取消。"))
            return
        gate: Optional[threading.Event] = None
        try:
            gate = threading.Event()
            self.emit("prepare", gate)
            if not gate.wait(3.0):
                raise RuntimeError("CueRelay 主窗口未及时隐藏，已取消本次操作。")
            result = work()
            if isinstance(result, str) and result:
                self.emit("log", ("success", result))
        except Exception as exc:
            self.emit("log", ("error", f"{label}失败：{friendly_error(exc)}"))
        finally:
            if gate is not None and not gate.is_set():
                gate.set()
            self.emit("restore", None)
            self._window_lock.release()
            self.emit("refresh", None)
            # 界面靠这个事件收尾：动作失败了也要把"正在读取…"这类临时状态复位，
            # 否则一次拿不到锁就会让按钮永远卡在进行中。
            self.emit("action_done", label)

    def test_paste(self, content: str) -> bool:
        """只粘贴不发送，用来验证识别结果；和正式任务共用同一把窗口锁。"""

        if not str(content or "").strip():
            return False
        settings = self.store.settings()

        def work() -> str:
            Runner(
                settings,
                lambda level, message: self.emit("log", (level, message)),
                exclude_hwnd=self.exclude_hwnd,
                emit=self.emit,
            ).paste_only(content)
            self._persist_composer(settings)
            return ""

        return self.run_exclusive(work, "粘贴测试")

    # -- 主循环 --------------------------------------------------------

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._scan()
            except Exception as exc:
                self.emit("log", ("error", f"调度异常：{friendly_error(exc)}"))
            self._wake.wait(0.5)
            self._wake.clear()

    def _scan(self) -> None:
        if self._paused:
            return
        now = now_local()
        catch_up = self._catch_up()
        for task_id, next_run, enabled in self.store.index():
            if self._stop.is_set():
                return
            if not enabled or next_run is None or next_run > now:
                continue
            if (now - next_run).total_seconds() > catch_up:
                self._skip_overdue(task_id, now, catch_up)
            else:
                self.trigger(task_id, "schedule")

    def _skip_overdue(self, task_id: str, now: _dt.datetime, catch_up: int) -> None:
        task = self.store.get(task_id)
        if not task or not task.get("enabled"):
            return
        message = config.missed_schedule_message(catch_up)
        if task.get("schedule") == "once":
            self.store.update_task(
                task_id,
                enabled=False,
                next_run=None,
                status="expired",
                last_error=message,
            )
        else:
            future = store_module.advance_next_run_past_now(task, now)
            if future is None:
                return
            self.store.update_task(
                task_id,
                next_run=iso_datetime(future),
                status="waiting",
                last_error=message,
            )
        self.emit("log", ("warning", f"已跳过：{task.get('name') or task_id}（{message}）"))
        self.emit("refresh", None)

    # -- 执行 ----------------------------------------------------------

    def _advance_after_start(self, task: dict[str, Any], run_time: _dt.datetime) -> None:
        updates: dict[str, Any] = {"status": "running", "last_error": ""}
        schedule = task.get("schedule")
        if schedule == "once":
            updates["enabled"] = False
            updates["next_run"] = None
        elif schedule == "daily":
            candidate = parse_datetime(task.get("next_run")) or run_time
            while candidate <= run_time:
                candidate += _dt.timedelta(days=1)
            updates["next_run"] = iso_datetime(candidate)
        else:
            minutes = max(1, int(task.get("interval_minutes", 60) or 60))
            updates["next_run"] = iso_datetime(run_time + _dt.timedelta(minutes=minutes))
        self.store.update_task(str(task.get("id")), **updates)

    def _execute(self, task_id: str, reason: str, attempt: int = 0,
                 expected: Optional[dict[str, Any]] = None) -> None:
        started = time.monotonic()
        if not self._window_lock.acquire(timeout=180):
            with self._running_lock:
                self._running.discard(task_id)
            self.emit("log", ("error", "上一个任务长时间未结束，本次执行已取消。"))
            return

        gate: Optional[threading.Event] = None
        runner: Optional[Runner] = None
        try:
            task = self.store.get(task_id)
            if not task or self._stop.is_set():
                return
            if reason == "retry" and (self._paused or task != expected):
                self.emit("log", ("info", "调度已暂停或任务已变化，取消上次失败产生的重试。"))
                return

            run_time = now_local()
            if reason == "schedule":
                self._advance_after_start(task, run_time)
            else:
                self.store.update_task(task_id, status="running", last_error="")
            self.emit("refresh", None)

            gate = threading.Event()
            self.emit("prepare", gate)
            if not gate.wait(3.0):
                raise RuntimeError("CueRelay 主窗口未及时隐藏，已取消本次操作。")

            settings = self.store.settings()
            runner = Runner(
                settings,
                lambda level, message: self.emit("log", (level, message)),
                exclude_hwnd=self.exclude_hwnd,
                emit=self.emit,
            )
            runner.run_task(task)

            self._persist_composer(settings)
            elapsed = int((time.monotonic() - started) * 1000)
            self.store.finish_run(task, True, "", elapsed, attempt)
            self.emit("refresh", None)
            self.emit("history", None)
        except Exception as exc:
            message = friendly_error(exc)
            elapsed = int((time.monotonic() - started) * 1000)
            task = self.store.get(task_id)
            if task is not None:
                self.store.finish_run(task, False, message, elapsed, attempt)
                if reason == "schedule" and task.get("schedule") == "once":
                    self.store.update_task(task_id, enabled=False, next_run=None)
            self.emit("log", ("error", f"任务失败：{message}"))
            self.emit("refresh", None)
            self.emit("history", None)
            if task is not None:
                self._maybe_retry(task, message, attempt, runner)
        finally:
            if gate is not None and not gate.is_set():
                gate.set()
            if gate is not None:
                self.emit("restore", None)
            with self._running_lock:
                self._running.discard(task_id)
            self._window_lock.release()

    def _maybe_retry(
        self,
        task: dict[str, Any],
        message: str,
        attempt: int,
        runner: Optional[Runner],
    ) -> None:
        """失败后按设置重排一次。

        只有「还没把内容交出去」的失败才重试。已经点过发送再重来一遍，
        结果可能是同一个提示词发出去两次——那比失败更糟。
        """

        try:
            limit = int(task.get("retry_limit") or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0 or attempt >= limit:
            return
        if runner is not None and runner.pasted and not runner.sent:
            self.emit("log", ("warning", "已尝试粘贴，草稿可能仍在输入框，停止自动重试以免追加。"))
            return
        if runner is not None and runner.sent:
            self.emit("log", ("warning", "内容已经提交过，不做自动重试，避免重复发送。"))
            return
        try:
            delay = max(5, min(600, int(task.get("retry_delay") or 30)))
        except (TypeError, ValueError):
            delay = 30
        task_id = str(task.get("id") or "")
        if not task_id:
            return
        self.emit(
            "log",
            ("warning", f"{delay} 秒后自动重试（第 {attempt + 1}/{limit} 次）：{message}"),
        )
        # 单次任务在首次调度时已经自动禁用，因此比较失败收尾后的完整快照。
        expected = self.store.get(task_id)
        if expected is None:
            return
        def retry():
            if not self._stop.is_set():
                self.trigger(task_id, "retry", attempt + 1, expected)
        timer = threading.Timer(delay, retry)
        timer.daemon = True
        timer.start()

    def _persist_composer(self, settings: dict[str, Any]) -> None:
        """把运行期识别到的输入框位置写回，供下次识别失败时兜底。"""

        rect = settings.get("composer_rect")
        frame = settings.get("composer_frame")
        if not rect or not frame:
            return
        current = self.store.settings()
        if current.get("composer_rect") == rect and current.get("composer_frame") == frame:
            return
        self.store.update_settings(composer_rect=rect, composer_frame=frame)
