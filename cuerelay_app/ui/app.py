# -*- coding: utf-8 -*-
"""主窗口。

三个视图：任务、日志、设置。左侧窄导航栏常驻，右侧内容区切换。
没有装饰性文案、没有 emoji、没有动画，只有层级、留白和可读的字号。
"""

from __future__ import annotations

import datetime as _dt
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable, Optional

from .. import apps as apps_module
from .. import codexdb, config, locator, store as store_module, templates, winapi
from ..automation import AutomationError
from ..config import friendly_error, iso_datetime, now_local, parse_datetime
from ..hotkey import DEFAULT_LABEL as HOTKEY_LABEL
from ..hotkey import GlobalHotkey, VirtualCapture
from ..scheduler import Scheduler
from ..store import (
    CLOSE_ACTION_LABELS,
    CLOSE_ACTIONS,
    KIND_LABELS,
    TaskStore,
    advance_next_run_past_now,
    content_snippet,
    is_lifecycle,
    kind_label,
    next_run_text,
    normalize_close_action,
    normalize_snippet,
    task_state,
)
from ..toolbox import Toolbox, ToolboxError
from ..tray import Tray
from .calibrate import CalibrationDialog
from .chats import ChatBrowser
from .overlay import Overlay, apply_event
from .palette import Command, CommandPalette
from .theme import Theme
from .tidy import TidyDialog
from .widgets import Button, Field, ScrollArea, Segmented, Switch, TextArea, card, dispatch_wheel, add_text_scrollbar

ACTION_OPTIONS = (("click", "点击发送"), ("enter", "Enter 发送"))
SCHEDULE_OPTIONS = (("once", "单次"), ("daily", "每天"), ("interval", "间隔"))
KIND_OPTIONS = (("prompt", "发送提示词"), ("launch", "启动应用"), ("close", "关闭应用"))
DELAY_OPTIONS = (("0.8", "0.8 秒"), ("1.2", "1.2 秒"), ("1.8", "1.8 秒"), ("2.5", "2.5 秒"))
THEME_OPTIONS = (("light", "浅色"), ("dark", "深色"))
FILTER_OPTIONS = (("all", "全部"), ("info", "信息"), ("success", "成功"), ("warning", "警告"), ("error", "错误"))
LOG_MODE_OPTIONS = (("log", "运行日志"), ("history", "执行记录"))

# 分组默认展开状态。失败要立刻看到，"已停止"往往是几十条历史，默认收起，
# 否则一打开就是一大片同名的旧任务。
GROUP_DEFAULT_OPEN = {"active": True, "failed": True, "idle": False}


def _clip(text: str, limit: int) -> str:
    """压成一行并截断，用于状态行这类只有一行的位置。"""

    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _empty_draft() -> dict[str, Any]:
    now = now_local()
    return {
        "id": None,
        "kind": "prompt",
        "name": "",
        "content": "",
        "conversation": "",
        "schedule": "once",
        "date": now.strftime("%Y-%m-%d"),
        "time": (now + _dt.timedelta(minutes=5)).strftime("%H:%M"),
        "interval": "60",
        "action": "click",
        "enabled": True,
        # 失败重试只对"还没把内容交出去"的失败生效，默认关闭：
        # 大多数失败是额度或网络问题，重试只会白等一轮。
        "retry": "0",
        "retry_delay": "30",
    }


class App:
    def __init__(self, root: tk.Tk, store: TaskStore, mutex_handle: Any = None) -> None:
        self.root = root
        self.store = store
        self.mutex_handle = mutex_handle
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.root_hwnd = 0
        self.view = "tasks"
        self.selected_id: Optional[str] = None
        self.draft = _empty_draft()
        self._baseline: Optional[tuple] = None
        self._task_drafts: dict[Optional[str], tuple[dict, Optional[tuple], float, str, float]] = {}
        self._row_widgets: dict[str, dict[str, Any]] = {}
        # 任务列表的控件池。以前每刷新一次就把整列控件销毁重建，Tk 在 Windows
        # 上不做双缓冲，重建过程中会露出底色——就是那一下频闪。改成建一次、
        # 之后只改文字和颜色，列表再长也不会闪。
        self._task_rows: list[dict[str, Any]] = []
        self._task_heads: list[dict[str, Any]] = []
        self._task_empty: Optional[dict[str, Any]] = None
        self._list_signature: Optional[tuple] = None
        self._group_open: dict[str, bool] = {}
        self._log_lines: list[tuple[str, str]] = []
        self._log_filter = "all"
        self._calibrated_at = str(self.store.setting("calibrated_at") or "")

        # 片段编辑器的状态。和任务草稿一样，靠"签名"判断有没有未保存的修改。
        self.selected_snippet_id: Optional[str] = None
        self._snippet_baseline: Optional[tuple] = None
        self._snippet_rows: dict[str, dict[str, Any]] = {}
        # 片段列表也用控件池：搜索框每敲一个字都会重刷，销毁重建就是一路闪。
        self._snippet_pool: list[dict[str, Any]] = []
        self._snippet_empty: Optional[dict[str, Any]] = None

        # 对话列表读的是 Codex 的本地库，不是截屏。一次读完全部记录只要几十毫秒，
        # 所以它是"进页面自动读一次 + 手动刷新"，不需要定时轮询。
        self._library: Optional[codexdb.Library] = None
        self._conversations: list[codexdb.ThreadRecord] = []
        self._conversation_scanning = False
        self._chats_loaded = False

        self._palette: Optional[CommandPalette] = None
        self._apps_poll_id: Optional[str] = None
        self._opening_target = False
        self._log_mode = "log"
        self._snippet_signature: Optional[tuple] = None

        # 全局热键。动作执行期间窗口是自己藏起来的，那时按热键不能再把它拉出来，
        # 否则会盖在目标窗口上，正好挡住自动化要点的位置。
        self._hotkey: Optional[GlobalHotkey] = None
        self._hidden_for_action = False
        self._before_action_state = "normal"

        # 托盘。_in_tray 表示"窗口是用户主动收起来的"，执行完任务不能顺手把它
        # 弹回来——那会让用户以为程序自己跳出来了。
        self._tray: Optional[Tray] = None
        self._in_tray = False
        self._tray_hinted = False
        self._tray_tip = ""
        self._last_history_id = ""

        # 置顶窗口排查。_topmost_pending 是上一次查出来的嫌疑人——按钮按它决定
        # 是"再查一次"还是"取消置顶"。
        self._topmost_busy = False
        self._topmost_pending: list[dict[str, Any]] = []

        settings = self.store.settings()
        self.theme = Theme(str(settings.get("theme") or "light"), winapi.get_system_dpi())
        self.overlay = Overlay(self.root, self.theme)

        self._create_variables(settings)
        self._configure_root()
        self._build()
        self._start_scheduler()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._after_ids: list[str] = []
        self._after_ids.append(self.root.after(120, self._drain_events))
        self._after_ids.append(self.root.after(200, self._capture_root_hwnd))

        self.refresh_tasks(force=True)
        if not self._select_initial_task():
            self._sync_editor_from_draft()
            self._baseline = self._editor_signature()
            self._set_status(f"配置文件：{config.DATA_PATH.name}")
        self._refresh_apps()
        self._apps_poll_id = self.root.after(2500, self._poll_apps)
        self._bind_shortcuts()
        self.refresh_snippets()
        self._start_hotkey()
        self._start_tray()
        if not str(self.store.setting("v2ray_path") or ""):
            # 第一次打开就顺手找一下 v2rayN，省得用户还要自己去点「自动检测」。
            threading.Thread(target=self._autodetect_v2ray, daemon=True).start()
        if self._tray is not None and bool(self.store.setting("start_hidden", False)):
            # 开机自启时直接进托盘：开机第一屏不该被一个定时器挡住。
            self._hide_to_tray(silent=True)

    # ------------------------------------------------------------------
    # 初始化
    # ------------------------------------------------------------------

    def _create_variables(self, settings: dict[str, Any]) -> None:
        self.name_var = tk.StringVar(value=self.draft["name"])
        self.kind_var = tk.StringVar(value=self.draft["kind"])
        self.conversation_var = tk.StringVar(value=self.draft["conversation"])
        self.schedule_var = tk.StringVar(value=self.draft["schedule"])
        self.date_var = tk.StringVar(value=self.draft["date"])
        self.time_var = tk.StringVar(value=self.draft["time"])
        self.interval_var = tk.StringVar(value=self.draft["interval"])
        self.action_var = tk.StringVar(value=self.draft["action"])
        self.retry_var = tk.StringVar(value=self.draft["retry"])
        self.retry_delay_var = tk.StringVar(value=self.draft["retry_delay"])
        self.enabled_var = tk.BooleanVar(value=bool(self.draft["enabled"]))
        self.filter_var = tk.StringVar(value="")
        self.log_filter_var = tk.StringVar(value="all")
        self.log_mode_var = tk.StringVar(value="log")
        self.snippet_name_var = tk.StringVar(value="")
        self.snippet_filter_var = tk.StringVar(value="")
        self.snippet_count_var = tk.StringVar(value="0 个片段")
        self.chat_status_var = tk.StringVar(value="还没有扫描")

        self.theme_var = tk.StringVar(value=str(settings.get("theme") or "light"))
        self.topmost_var = tk.BooleanVar(value=bool(settings.get("always_on_top", True)))
        self.restore_var = tk.BooleanVar(value=bool(settings.get("restore_target_geometry", True)))
        self.recognition_var = tk.BooleanVar(value=bool(settings.get("recognition_enabled", True)))
        self.verify_paste_var = tk.BooleanVar(value=bool(settings.get("verify_paste", True)))
        self.verify_send_var = tk.BooleanVar(value=bool(settings.get("verify_send", True)))
        self.strict_var = tk.BooleanVar(value=bool(settings.get("strict_conversation", True)))
        self.overlay_var = tk.BooleanVar(value=bool(settings.get("show_overlay", True)))
        self.keywords_var = tk.StringVar(value=str(settings.get("target_keywords") or ""))
        self.lock_window_var = tk.StringVar(value=self._lock_window_text(settings))
        self.force_size_var = tk.BooleanVar(value=bool(settings.get("force_window_size", False)))
        self.window_size_var = tk.StringVar(value=str(settings.get("target_window_size") or ""))
        self.auto_launch_var = tk.BooleanVar(value=bool(settings.get("auto_launch_target", True)))
        self.v2ray_path_var = tk.StringVar(value=str(settings.get("v2ray_path") or ""))
        self.launch_v2ray_var = tk.BooleanVar(value=bool(settings.get("launch_v2ray_first", True)))
        self.autostart_var = tk.BooleanVar(value=apps_module.autostart_enabled())
        self.hotkey_var = tk.BooleanVar(value=bool(settings.get("global_hotkey", True)))
        self.tray_var = tk.BooleanVar(value=bool(settings.get("tray_enabled", True)))
        self.minimize_tray_var = tk.BooleanVar(value=bool(settings.get("minimize_to_tray", True)))
        self.start_hidden_var = tk.BooleanVar(value=bool(settings.get("start_hidden", False)))
        self.close_action_var = tk.StringVar(
            value=normalize_close_action(settings.get("close_action", "tray"))
        )
        self.catch_up_var = tk.StringVar(value=str(int(settings.get("catch_up_seconds", 300) or 300) // 60))
        try:
            saved_delay = float(settings.get("step_delay_seconds", 1.2))
        except (TypeError, ValueError):
            saved_delay = 1.2
        nearest = min((0.8, 1.2, 1.8, 2.5), key=lambda value: abs(value - saved_delay))
        self.delay_var = tk.StringVar(value=f"{nearest:g}")

        self.status_var = tk.StringVar(value="")
        self.target_var = tk.StringVar(value="尚未识别目标窗口")
        self.calibrated_var = tk.StringVar(value="")
        self.count_var = tk.StringVar(value="")
        self.engine_var = tk.StringVar(value="调度未启动")
        self.anchor_vars = {
            "composer": tk.StringVar(value=""),
            "send": tk.StringVar(value=""),
            "search": tk.StringVar(value=""),
        }

        # 只注册一次；界面重建时不会重复累积。
        self.filter_var.trace_add("write", lambda *_: self.refresh_tasks(force=True))
        self.snippet_filter_var.trace_add("write", lambda *_: self.refresh_snippets(force=True))

    def _configure_root(self) -> None:
        theme = self.theme
        dpi = winapi.get_system_dpi()
        try:
            self.root.tk.call("tk", "scaling", max(1.0, dpi / 72.0))
        except tk.TclError:
            pass
        theme.detect_fonts(self.root)
        self.root.title(f"{config.APP_NAME} {config.APP_VERSION}")
        if config.ICON_PATH.exists():
            try:
                self.root.iconbitmap(default=str(config.ICON_PATH))
            except tk.TclError:
                pass
        self.root.configure(bg=theme.c("bg"))
        self.root.minsize(theme.px(880), theme.px(580))
        self.root.bind_all("<MouseWheel>", dispatch_wheel)
        self.root.bind("<FocusIn>", self._restore_topmost_on_focus, add="+")
        # 最小化时收进托盘。绑在 root 上，子控件的 Unmap 会冒泡上来。
        self.root.bind("<Unmap>", self._on_unmap, add="+")

        # 默认尺寸按屏幕可用区域收敛，避免在 1366×768 或高缩放下超出屏幕。
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        default_width = min(theme.px(1180), int(screen_width * 0.92))
        default_height = min(theme.px(820), int(screen_height * 0.88))

        saved = self.store.setting("window_size")
        applied = False
        if isinstance(saved, str) and "x" in saved:
            try:
                size_part = saved.split("+")[0]
                saved_width = int(size_part.split("x")[0])
                saved_height = int(size_part.split("x")[1])
            except (IndexError, ValueError):
                saved_width = saved_height = 0
            # 超出屏幕或小于最小尺寸的旧记录直接丢弃，按当前屏幕重新决定。
            if (
                theme.px(880) <= saved_width <= screen_width
                and theme.px(580) <= saved_height <= screen_height
            ):
                try:
                    self.root.geometry(saved)
                    applied = True
                except tk.TclError:
                    applied = False
        if not applied:
            self.root.geometry(f"{default_width}x{default_height}")

    # ------------------------------------------------------------------
    # 构建界面
    # ------------------------------------------------------------------

    def _build(self) -> None:
        for child in self.root.winfo_children():
            child.destroy()
        theme = self.theme
        self.root.configure(bg=theme.c("bg"))
        self._row_widgets.clear()
        # 主题重建会把控件全部换掉，池子里的引用也跟着失效，必须一起清空。
        self._task_rows.clear()
        self._task_heads.clear()
        self._task_empty = None
        self._snippet_pool.clear()
        self._snippet_empty = None
        self._build_style()

        # 根窗口统一使用 grid，避免 pack 的 expand 抢占状态栏空间。
        self.root.grid_rowconfigure(2, weight=1)
        self.root.grid_columnconfigure(0, weight=1)

        header = self._build_header()
        header.grid(row=0, column=0, sticky="ew")
        tk.Frame(self.root, bg=theme.c("border"), height=1).grid(row=1, column=0, sticky="ew")

        body = tk.Frame(self.root, bg=theme.c("bg"))
        body.grid(row=2, column=0, sticky="nsew")
        self._build_rail(body)
        self._build_content(body)

        self._build_statusbar()

        self._apply_topmost()
        self._apply_frame_theme()
        self._render_log()
        self._apply_view()
        self._apply_selection()

    def _apply_frame_theme(self) -> None:
        """标题栏跟随主题；句柄还没拿到时留给 _capture_root_hwnd 补上。"""

        if not self.root_hwnd:
            return
        try:
            winapi.set_dark_frame(self.root_hwnd, self.theme.mode == "dark")
        except Exception:
            pass

    def _build_style(self) -> None:
        theme = self.theme
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Cue.Vertical.TScrollbar",
            troughcolor=theme.c("bg"),
            background=theme.c("border_strong"),
            bordercolor=theme.c("bg"),
            arrowcolor=theme.c("text_3"),
            arrowsize=theme.px(14),
            width=theme.px(14),
            relief="flat",
        )
        style.map(
            "Cue.Vertical.TScrollbar",
            background=[("active", theme.c("text_3"))],
        )

    def _build_header(self) -> tk.Frame:
        theme = self.theme
        header = tk.Frame(self.root, bg=theme.c("surface"), height=theme.px(58))
        header.pack_propagate(False)

        inner = tk.Frame(header, bg=theme.c("surface"))
        inner.pack(fill="both", expand=True, padx=theme.px(22))
        tk.Label(
            inner,
            text=config.APP_NAME,
            bg=theme.c("surface"),
            fg=theme.c("text"),
            font=theme.font("title"),
        ).pack(side="left")

        self.target_label = tk.Label(
            inner,
            textvariable=self.target_var,
            bg=theme.c("surface"),
            fg=theme.c("text_3"),
            font=theme.font("small"),
        )
        self.target_label.pack(side="left", padx=(theme.px(16), 0))

        Switch(
            inner,
            theme,
            "窗口置顶",
            self.topmost_var,
            command=self._toggle_topmost,
            bg_key="surface",
        ).pack(side="right")
        return header

    def _build_rail(self, parent: tk.Frame) -> None:
        theme = self.theme
        rail = tk.Frame(parent, bg=theme.c("bg"), width=theme.px(146))
        rail.pack(side="left", fill="y")
        rail.pack_propagate(False)

        items = tk.Frame(rail, bg=theme.c("bg"))
        items.pack(fill="x", pady=(theme.px(16), 0))

        self.rail_items: dict[str, dict[str, Any]] = {}
        for key, text in (
            ("tasks", "任务"),
            ("snippets", "片段"),
            ("chats", "对话"),
            ("apps", "应用"),
            ("log", "日志"),
            ("settings", "设置"),
        ):
            item = tk.Frame(items, bg=theme.c("bg"), cursor="hand2")
            item.pack(fill="x", pady=(0, theme.px(2)))
            bar = tk.Frame(item, bg=theme.c("bg"), width=theme.px(3))
            bar.pack(side="left", fill="y")
            label = tk.Label(
                item,
                text=text,
                bg=theme.c("bg"),
                fg=theme.c("text_2"),
                font=theme.font("body"),
                anchor="w",
                padx=theme.px(16),
                pady=theme.px(8),
                cursor="hand2",
            )
            label.pack(side="left", fill="both", expand=True)
            for widget in (item, label):
                widget.bind("<Button-1>", lambda _event, k=key: self.show_view(k))
            self.rail_items[key] = {"frame": item, "bar": bar, "label": label}

        # 底部只留调度状态。版本号和「Ctrl+K 命令」都是装饰：版本号属于
        # 设置页，快捷键在命令面板自己身上写一次就够了。
        bottom = tk.Frame(rail, bg=theme.c("bg"))
        bottom.pack(side="bottom", fill="x", padx=theme.px(19), pady=theme.px(16))
        tk.Label(
            bottom,
            textvariable=self.engine_var,
            bg=theme.c("bg"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="w",
            justify="left",
        ).pack(fill="x")

    def _build_content(self, parent: tk.Frame) -> None:
        theme = self.theme
        content = tk.Frame(parent, bg=theme.c("bg"))
        content.pack(side="left", fill="both", expand=True, padx=(0, theme.px(20)), pady=(0, theme.px(12)))
        content.grid_rowconfigure(0, weight=1)
        content.grid_columnconfigure(0, weight=1)

        self.views: dict[str, tk.Frame] = {}
        for key in ("tasks", "snippets", "chats", "apps", "log", "settings"):
            frame = tk.Frame(content, bg=theme.c("bg"))
            frame.grid(row=0, column=0, sticky="nsew")
            self.views[key] = frame

        self._build_tasks_view(self.views["tasks"])
        self._build_snippets_view(self.views["snippets"])
        self._build_chats_view(self.views["chats"])
        self._build_apps_view(self.views["apps"])
        self._build_log_view(self.views["log"])
        self._build_settings_view(self.views["settings"])
        for key in ("settings", "apps"):
            self._fit_page_labels(self.views[key])

    def _page_header(
        self,
        parent: tk.Frame,
        title: str,
        meta: Any = "",
        actions: tuple = (),
        top_pad: int = 16,
    ) -> tuple[tk.Frame, tk.Label]:
        """每个页面顶部同一条横栏：左边标题和一句短信息，右边动作。

        以前六个页面各写一套：任务页干脆没有标题，对话页有标题还带一句说明，
        日志页只有标题。同一层级的页面长得不一样，用户每切一次都要重新认一遍。
        """

        theme = self.theme
        head = tk.Frame(parent, bg=theme.c("bg"))
        head.pack(fill="x", pady=(theme.px(top_pad), theme.px(12)))
        tk.Label(
            head,
            text=title,
            bg=theme.c("bg"),
            fg=theme.c("text"),
            font=theme.font("title"),
            anchor="w",
        ).pack(side="left")
        meta_label = tk.Label(
            head,
            textvariable=meta if isinstance(meta, tk.StringVar) else None,
            text="" if isinstance(meta, tk.StringVar) else str(meta),
            bg=theme.c("bg"),
            fg=theme.c("text_3"),
            font=theme.font("small"),
            anchor="w",
        )

        # 从右往左排，最后传进来的那个按钮落在最右边——也就是主按钮。
        for text, command, kind in reversed(actions):
            Button(head, theme, text, command, kind=kind, size="sm").pack(
                side="right", padx=(theme.px(6), 0)
            )
        meta_label.configure(justify="left", wraplength=theme.px(420))
        meta_label.pack(side="left", fill="x", expand=True, padx=(theme.px(10), 0))
        meta_label.bind("<Configure>", self._fit_wrapped_label, add="+")
        return head, meta_label

    @staticmethod
    def _fit_wrapped_label(event):
        width = max(24, event.width - 8)
        if event.width > 12 and int(event.widget.cget("wraplength")) != width:
            event.widget.configure(wraplength=width)

    def _fit_page_labels(self, parent):
        for child in parent.winfo_children():
            if isinstance(child, tk.Label) and int(child.cget("wraplength")) > 0:
                child.bind("<Configure>", self._fit_wrapped_label, add="+")
            elif isinstance(child, (tk.Frame, tk.Canvas)):
                self._fit_page_labels(child)

    def _build_statusbar(self) -> None:
        theme = self.theme
        bar = tk.Frame(self.root, bg=theme.c("bg"), height=theme.px(30))
        bar.grid(row=4, column=0, sticky="ew")
        bar.grid_propagate(False)
        tk.Label(
            bar,
            textvariable=self.status_var,
            bg=theme.c("bg"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="w",
        ).pack(side="left", padx=theme.px(22))
        # 任务数量已经在列表表头显示，这里不再重复一遍。
        tk.Frame(self.root, bg=theme.c("border"), height=1).grid(row=3, column=0, sticky="ew")

    # ------------------------------------------------------------------
    # 任务视图
    # ------------------------------------------------------------------

    def _build_tasks_view(self, parent: tk.Frame) -> None:
        theme = self.theme
        self._page_header(
            parent,
            "任务",
            self.count_var,
            (("整理", self.tidy_tasks, "ghost"), ("新建", self.new_task, "ghost")),
        )

        body = tk.Frame(parent, bg=theme.c("bg"))
        body.pack(fill="both", expand=True)

        left = tk.Frame(body, bg=theme.c("bg"), width=theme.px(286))
        left.pack(side="left", fill="y")
        left.pack_propagate(False)

        search = Field(left, theme, "", self.filter_var, bg_key="bg", placeholder="搜索名称或内容")
        search.pack(fill="x", pady=(0, theme.px(10)))
        search.entry.configure(font=theme.font("small"))

        list_wrap = tk.Frame(left, bg=theme.c("bg"))
        list_wrap.pack(fill="both", expand=True)
        self.list_scroll = ScrollArea(list_wrap, theme, "bg")
        self.list_scroll.pack(fill="both", expand=True)
        self.list_body = self.list_scroll.body
        # 用 grid 而不是 pack：池子里的行要能按"第几行"直接摆位置，
        # pack 只能按顺序重排，重排就得先摘下来再挂上去，又是一次重绘。
        self.list_body.grid_columnconfigure(0, weight=1)

        right = tk.Frame(body, bg=theme.c("bg"))
        right.pack(side="left", fill="both", expand=True, padx=(theme.px(20), 0))
        right.grid_rowconfigure(0, weight=1)
        right.grid_columnconfigure(0, weight=1)

        self.editor_scroll = ScrollArea(right, theme, "bg")
        self.editor_scroll.grid(row=0, column=0, sticky="nsew")
        self._build_editor(self.editor_scroll.body)

        actions = tk.Frame(right, bg=theme.c("bg"))
        actions.grid(row=1, column=0, sticky="ew", pady=(theme.px(12), 0))
        self.delete_button = Button(actions, theme, "删除", self.delete_task, kind="danger")
        self.delete_button.pack(side="left")
        # 主按钮只有一个：立刻把这条提示词发出去。保存是次要动作。
        self.run_button = Button(actions, theme, "立即执行", self.save_and_run, kind="primary")
        self.run_button.pack(side="right")
        self.save_button = Button(actions, theme, "保存", self.save_task, kind="ghost")
        self.save_button.pack(side="right", padx=(0, theme.px(8)))
        self.editor_state = tk.Label(
            actions,
            text="",
            bg=theme.c("bg"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="w",
        )
        self.editor_state.pack(side="left", padx=(theme.px(12), 0))

    # ------------------------------------------------------------------
    # 片段视图
    # ------------------------------------------------------------------

    def _empty_state(
        self,
        parent: tk.Frame,
        title: str,
        action_text: str = "",
        action: Optional[Callable[[], None]] = None,
        bg_key: str = "bg",
    ) -> None:
        """空列表里那块东西：一句短话，最多一个按钮，垂直居中。

        以前是一句"点右上角「新建」"贴在左上角——一大片空白里飘着一行小字，
        看起来像界面没加载完。
        """

        theme = self.theme
        holder = tk.Frame(parent, bg=theme.c(bg_key))
        holder.pack(fill="both", expand=True, pady=theme.px(48))
        tk.Label(
            holder,
            text=title,
            bg=theme.c(bg_key),
            fg=theme.c("text_3"),
            font=theme.font("small"),
            anchor="center",
            justify="center",
        ).pack(fill="x")
        if action_text and action is not None:
            Button(holder, theme, action_text, action, kind="ghost", size="sm").pack(
                pady=(theme.px(12), 0)
            )

    def _build_snippets_view(self, parent: tk.Frame) -> None:
        theme = self.theme
        self._page_header(
            parent,
            "片段",
            self.snippet_count_var,
            (("新建", self.new_snippet, "ghost"),),
        )

        split = tk.Frame(parent, bg=theme.c("bg"))
        split.pack(fill="both", expand=True)

        left = tk.Frame(split, bg=theme.c("bg"), width=theme.px(286))
        left.pack(side="left", fill="y")
        left.pack_propagate(False)

        search = Field(left, theme, "", self.snippet_filter_var, bg_key="bg", placeholder="搜索片段")
        search.pack(fill="x", pady=(0, theme.px(10)))
        search.entry.configure(font=theme.font("small"))

        wrap = tk.Frame(left, bg=theme.c("bg"))
        wrap.pack(fill="both", expand=True)
        self.snippet_scroll = ScrollArea(wrap, theme, "bg")
        self.snippet_scroll.pack(fill="both", expand=True)
        self.snippet_list_body = self.snippet_scroll.body
        # 和任务列表同一个道理：按行号摆位置，切筛选时不重排整列。
        self.snippet_list_body.grid_columnconfigure(0, weight=1)

        right = tk.Frame(split, bg=theme.c("bg"))
        right.pack(side="left", fill="both", expand=True, padx=(theme.px(20), 0))
        right.grid_rowconfigure(0, weight=1)
        right.grid_columnconfigure(0, weight=1)

        # 片段编辑器不用外层滚动：内容框自己会滚，外层再套一层只会让卡片
        # 停在自然高度，下面留一大块空白。
        pad = theme.px(20)
        outer, body = card(right, theme, "surface")
        outer.grid(row=0, column=0, sticky="nsew")
        self.snippet_title = tk.Label(
            body,
            text="新建片段",
            bg=theme.c("surface"),
            fg=theme.c("text"),
            font=theme.font("title"),
            anchor="w",
        )
        self.snippet_title.pack(fill="x", padx=pad, pady=(pad, theme.px(16)))
        self.snippet_name_field = Field(body, theme, "名称", self.snippet_name_var)
        self.snippet_name_field.pack(fill="x", padx=pad)
        self.snippet_area = TextArea(body, theme, "内容", height=8, hint=templates.HELP)
        self.snippet_area.pack(fill="both", expand=True, padx=pad, pady=(theme.px(14), pad))

        actions = tk.Frame(right, bg=theme.c("bg"))
        actions.grid(row=1, column=0, sticky="ew", pady=(theme.px(12), 0))
        self.snippet_delete_button = Button(actions, theme, "删除", self.delete_snippet, kind="danger")
        self.snippet_delete_button.pack(side="left")
        # 片段的主按钮是「发送」：这个页面的意义就是把常用的话一句话发出去。
        Button(actions, theme, "发送", self.send_snippet, kind="primary").pack(side="right")
        Button(actions, theme, "填入任务", self.snippet_to_task, kind="ghost").pack(
            side="right", padx=(0, theme.px(8))
        )
        Button(actions, theme, "保存", self.save_snippet, kind="ghost").pack(
            side="right", padx=(0, theme.px(8))
        )
        # 片段底栏只放动作。以前这里挂一个状态标签，"已新建"会一直停在
        # 删除旁边，看起来像按钮的一部分。
        self.snippet_state = None

    def refresh_snippets(self, force: bool = False) -> None:
        if not hasattr(self, "snippet_list_body"):
            return
        items = self.store.snippets()
        total = len(items)
        keyword = self.snippet_filter_var.get().strip().lower()
        if keyword:
            items = [
                item
                for item in items
                if keyword in str(item.get("name") or "").lower()
                or keyword in str(item.get("content") or "").lower()
            ]
        # 常用的排前面：片段库的价值在于"那几句我天天用"。
        items.sort(key=lambda item: (-int(item.get("use_count") or 0), str(item.get("name") or "")))

        signature = tuple((item["id"], item["name"], int(item.get("use_count") or 0)) for item in items)
        if not force and signature == self._snippet_signature:
            self._paint_snippets()
            return
        self._snippet_signature = signature

        self._paint_snippet_list(items, keyword)

        self.snippet_count_var.set(f"{total} 个片段")
        self._paint_snippets()

    def _paint_snippet_list(self, items: list[dict[str, Any]], keyword: str) -> None:
        theme = self.theme
        self._snippet_rows.clear()
        used: list[tk.Widget] = []
        position = 0
        slot = 0

        if not items:
            empty = self._snippet_empty_parts()
            empty["label"].configure(
                text="没有匹配的片段" if keyword else "还没有片段",
                bg=theme.c("bg"),
                fg=theme.c("text_3"),
            )
            empty["frame"].configure(bg=theme.c("bg"))
            empty["frame"].grid(row=0, column=0, sticky="nsew", pady=theme.px(48))
        else:
            for item in items:
                parts = self._snippet_row(slot)
                slot += 1
                self._update_snippet_row(parts, item)
                parts["frame"].grid(row=position, column=0, sticky="ew", pady=(0, theme.px(2)))
                used.append(parts["frame"])
                position += 1
                self._snippet_rows[str(item["id"])] = parts

        self._recycle(self._snippet_pool, used)
        if items and self._snippet_empty is not None:
            try:
                self._snippet_empty["frame"].grid_remove()
            except tk.TclError:
                pass

    def _snippet_empty_parts(self) -> dict[str, Any]:
        if self._snippet_empty is None:
            theme = self.theme
            frame = tk.Frame(self.snippet_list_body, bg=theme.c("bg"))
            label = tk.Label(
                frame,
                text="",
                bg=theme.c("bg"),
                fg=theme.c("text_3"),
                font=theme.font("small"),
                anchor="center",
                justify="center",
            )
            label.pack(fill="x")
            self._snippet_empty = {"frame": frame, "label": label}
        return self._snippet_empty

    def _snippet_row(self, index: int) -> dict[str, Any]:
        while index >= len(self._snippet_pool):
            self._snippet_pool.append(self._create_snippet_row())
        return self._snippet_pool[index]

    def _create_snippet_row(self) -> dict[str, Any]:
        theme = self.theme
        row = tk.Frame(self.snippet_list_body, bg=theme.c("bg"), cursor="hand2")

        inner = tk.Frame(row, bg=theme.c("bg"))
        inner.pack(fill="x", padx=theme.px(10), pady=theme.px(7))

        name = tk.Label(
            inner,
            text="",
            bg=theme.c("bg"),
            fg=theme.c("text"),
            font=theme.font("body"),
            anchor="w",
            justify="left",
        )
        name.pack(fill="x")

        detail = tk.Label(
            inner,
            text="",
            bg=theme.c("bg"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="w",
            justify="left",
        )
        detail.pack(fill="x", pady=(theme.px(3), 0))

        parts: dict[str, Any] = {
            "frame": row,
            "inner": inner,
            "name": name,
            "detail": detail,
            "snippet_id": None,
        }
        for widget in (row, inner, name, detail):
            widget.bind("<Button-1>", lambda _event, p=parts: self._activate_snippet(p))
        return parts

    def _update_snippet_row(self, parts: dict[str, Any], snippet: dict[str, Any]) -> None:
        theme = self.theme
        parts["snippet_id"] = str(snippet["id"])
        parts["name"].configure(text=str(snippet.get("name") or ""), font=theme.font("body"))
        used = int(snippet.get("use_count") or 0)
        preview = " ".join(str(snippet.get("content") or "").split())
        if len(preview) > 40:
            preview = preview[:39] + "…"
        parts["detail"].configure(text=f"用过 {used} 次 · {preview}" if used else preview)
        self._paint_snippet_parts(parts)

    def _activate_snippet(self, parts: dict[str, Any]) -> None:
        snippet_id = parts.get("snippet_id")
        if snippet_id:
            self.select_snippet(snippet_id)

    def _paint_snippet_parts(self, parts: dict[str, Any]) -> None:
        theme = self.theme
        active = parts.get("snippet_id") is not None and parts["snippet_id"] == self.selected_snippet_id
        fill = theme.c("accent_soft") if active else theme.c("bg")
        for key in ("frame", "inner", "name", "detail"):
            try:
                parts[key].configure(bg=fill)
            except tk.TclError:
                pass
        parts["name"].configure(fg=theme.c("accent_label") if active else theme.c("text"))
        parts["detail"].configure(fg=theme.c("accent_label") if active else theme.c("text_3"))

    def _paint_snippets(self) -> None:
        for parts in self._snippet_rows.values():
            self._paint_snippet_parts(parts)

    def _snippet_signature_now(self) -> tuple:
        return (self.snippet_name_var.get().strip(), self.snippet_area.get())

    def _snippet_dirty(self) -> bool:
        if self._snippet_baseline is None:
            return bool(self.snippet_name_var.get().strip() or self.snippet_area.get().strip())
        return self._snippet_signature_now() != self._snippet_baseline

    def _confirm_discard_snippet(self) -> bool:
        if not self._snippet_dirty():
            return True
        return messagebox.askyesno("放弃修改", "当前片段有未保存的修改，确定放弃吗？", parent=self.root)

    def _set_snippet_state(self, text: str, tone: str = "text_3") -> None:
        """片段页的提示统一走状态栏。

        底栏那一格已经撤掉了：状态文字挂在动作按钮旁边会一直留着，看起来
        像按钮的一部分，也让底栏高度随内容变化。
        """

        if text:
            self._set_status(_clip(text, 40))

    def new_snippet(self) -> None:
        if not self._confirm_discard_snippet():
            return
        self.selected_snippet_id = None
        self.snippet_name_var.set("")
        self.snippet_area.set("")
        self._snippet_baseline = ("", "")
        self._paint_snippets()
        self._set_snippet_state("")
        self.snippet_area.text.focus_set()

    def select_snippet(self, snippet_id: str) -> None:
        if snippet_id == self.selected_snippet_id:
            return
        if not self._confirm_discard_snippet():
            return
        item = self.store.get_snippet(snippet_id)
        if item is None:
            return
        self.selected_snippet_id = snippet_id
        self.snippet_name_var.set(str(item.get("name") or ""))
        self.snippet_area.set(str(item.get("content") or ""))
        self._snippet_baseline = self._snippet_signature_now()
        self._paint_snippets()
        self._set_snippet_state("")

    def save_snippet(self) -> bool:
        content = self.snippet_area.get()
        if not content.strip():
            self._set_snippet_state("内容不能为空", "danger")
            return False
        name = self.snippet_name_var.get().strip()
        if self.selected_snippet_id:
            self.store.replace_snippet(self.selected_snippet_id, {"name": name, "content": content})
            message = "已保存"
        else:
            item = self.store.add_snippet({"name": name, "content": content})
            self.selected_snippet_id = str(item["id"])
            message = "已新建"
        self._snippet_baseline = self._snippet_signature_now()
        self.refresh_snippets(force=True)
        self._set_snippet_state(message, "success")
        return True

    def delete_snippet(self) -> None:
        if not self.selected_snippet_id:
            self._set_snippet_state("还没有选中片段", "warning")
            return
        name = self.snippet_name_var.get().strip() or "这个片段"
        if not messagebox.askyesno("删除片段", f"确定删除「{name}」吗？", parent=self.root):
            return
        self.store.delete_snippet(self.selected_snippet_id)
        self.new_snippet()
        self.refresh_snippets(force=True)
        self._set_snippet_state("已删除", "success")

    def send_snippet(self) -> None:
        """把片段立刻发出去。保存不是前提，但改了内容要先存下来。"""

        if not self.save_snippet():
            return
        snippet_id = self.selected_snippet_id
        content = self.snippet_area.get()
        name = self.snippet_name_var.get().strip() or "片段"

        def work(toolbox: Toolbox) -> str:
            outcome = toolbox.send(content, name=name)
            return outcome.message or "已发送"

        self._run_toolbox(f"发送「{name}」", work)
        if snippet_id:
            self.store.touch_snippet(snippet_id)
            self.refresh_snippets(force=True)

    def _begin_prefilled_task(self) -> bool:
        if self.selected_id is None:
            if not self._confirm_discard():
                return False
        else:
            if None in self._task_drafts:
                if not messagebox.askyesno("新建任务", "已有未保存的新任务，是否替换该草稿？", parent=self.root):
                    return False
                self._task_drafts.pop(None)
            self._stash_editor()
        self.selected_id = None
        self.draft = _empty_draft()
        self.editor_scroll.scroll_to_top()
        return True

    def snippet_to_task(self) -> None:
        """把片段变成一条新任务草稿。不直接保存，先让用户定计划。"""

        content = self.snippet_area.get()
        if not content.strip():
            self._set_snippet_state("内容不能为空", "danger")
            return
        if not self._begin_prefilled_task():
            return
        self.draft["name"] = self.snippet_name_var.get().strip()
        self.draft["content"] = content
        self._sync_editor_from_draft()
        self._baseline = ()
        self.editor_title.configure(text="新建任务")
        self.delete_button.set_enabled(False)
        self.editor_state.configure(text="未保存")
        self._apply_selection()
        self.show_view("tasks")
        self._set_status("已填入新任务，选好计划后保存")

    # ------------------------------------------------------------------
    # 对话视图
    # ------------------------------------------------------------------

    def _build_chats_view(self, parent: tk.Frame) -> None:
        theme = self.theme
        self._page_header(
            parent,
            "对话",
            self.chat_status_var,
            (
                ("新建对话", self.new_conversation, "ghost"),
                ("扫描对话", self.scan_conversations, "primary"),
            ),
        )

        self.chat_browser = ChatBrowser(
            parent,
            theme,
            on_open=self._open_record,
            on_new=self.new_conversation,
            on_refresh=self.scan_conversations,
            on_status=self.chat_status_var.set,
        )
        self.chat_browser.pack(fill="both", expand=True)

        # 切主题会把整页重建一次。重建后把已有的扫描结果直接放回去，
        # 不然换一次深浅色就要重新读一遍库，列表还会跳回顶部。
        if self._library is not None:
            self.chat_browser.show_library(self._library, animate=False)
        elif self._conversation_scanning:
            self.chat_browser.show_loading()

    def scan_conversations(self) -> None:
        """读 Codex 的本地库。

        这里**不**走调度器的窗口锁，也不隐藏主窗口：它只读文件，不碰鼠标键盘，
        和"往输入框里发消息"不是一类事。以前把它塞进窗口锁里，结果一是要先把
        自己藏起来（屏幕闪一下），二是那段代码签名对不上、一按就抛异常，
        界面上只剩一句"正在读取…"永远不动。
        """

        if self._conversation_scanning:
            return
        self._conversation_scanning = True
        self.chat_status_var.set("正在读取 Codex 本地库…")
        if hasattr(self, "chat_browser"):
            self.chat_browser.show_loading()
        emit = self.emit

        def work() -> None:
            try:
                library = codexdb.scan()
            except Exception as exc:  # noqa: BLE001 - 任何失败都要在界面上说清楚
                emit("chats", exc)
                return
            emit("chats", library)

        threading.Thread(target=work, name="cuerelay-chats", daemon=True).start()

    def _apply_conversations(self, payload: Any) -> None:
        self._conversation_scanning = False
        if isinstance(payload, Exception):
            message = friendly_error(payload)
            self.chat_status_var.set(f"读取失败：{_clip(message, 40)}")
            if hasattr(self, "chat_browser"):
                self.chat_browser.show_error(message)
            self.log("error", f"读取对话失败：{message}")
            return

        library = payload if isinstance(payload, codexdb.Library) else None
        if library is None:
            self.chat_status_var.set("读取结果无效")
            return

        self._library = library
        self._conversations = list(library.threads)
        self._chats_loaded = True
        if hasattr(self, "chat_browser"):
            self.chat_browser.show_library(library)
        counts = library.counts()
        self.log(
            "info",
            f"对话库：{counts['active']} 条（{counts['projects']} 个项目 / "
            f"{counts['loose']} 条无项目 / {counts['subagents']} 条子代理），"
            f"耗时 {library.elapsed_ms} ms",
        )
        for warning in library.warnings:
            self.log("warning", warning)

    def _open_record(self, record: codexdb.ThreadRecord) -> None:
        """在 Codex 里打开这条对话。

        仍然走已经验证过的那条链路：搜索标题 → 点结果 → 核对标题栏。
        本地库只负责"告诉我们要找哪一个"，不负责"怎么点"。
        """

        self.open_conversation(record.title)

    def open_conversation(self, title: str) -> None:
        def work(toolbox: Toolbox) -> str:
            return toolbox.open_conversation(title)

        self._run_toolbox(f"切换「{title}」", work)

    def new_conversation(self) -> None:
        self._run_toolbox("新建对话", lambda toolbox: toolbox.new_conversation())

    def stop_generation(self) -> None:
        self._run_toolbox("停止生成", lambda toolbox: toolbox.stop_generation())

    def clear_input(self) -> None:
        self._run_toolbox("清空输入框", lambda toolbox: toolbox.clear_input())

    # ------------------------------------------------------------------
    # 工具箱动作的公共入口
    # ------------------------------------------------------------------

    def _run_toolbox(self, label: str, work: Callable[[Toolbox], Any]) -> None:
        """把一次工具箱动作交给调度器执行。

        调度器会隐藏主窗口、拿到窗口锁、跑完再恢复——所以界面按钮和定时任务
        不会同时去点同一个窗口。
        """

        settings = self.store.settings()
        log = self.log_async
        emit = self.emit
        exclude = self.root_hwnd

        def runner() -> str:
            result = work(Toolbox(settings, log, exclude_hwnd=exclude, emit=emit))
            if isinstance(result, str) and result:
                return result
            return f"{label}完成"

        self.scheduler.run_exclusive(runner, label)
        self._set_status(f"{label}…")

    # ------------------------------------------------------------------
    # 应用视图
    # ------------------------------------------------------------------

    def _build_apps_view(self, parent: tk.Frame) -> None:
        theme = self.theme
        self._page_header(parent, "应用")

        scroll = ScrollArea(parent, theme, "bg")
        scroll.pack(fill="both", expand=True)
        body = scroll.body
        # 留给自检用：置顶排查卡在页面底部，截图前得滚下去。
        self.apps_scroll = scroll

        self.app_cards: dict[str, dict[str, Any]] = {}
        self._app_card(
            body,
            "codex",
            "ChatGPT / Codex",
            "优先恢复已有窗口，未运行时再启动。",
            [
                ("启动", lambda: self._app_launch_codex(), "primary"),
                ("关闭", lambda: self._app_close_codex(), "ghost"),
            ],
        )
        self._app_card(
            body,
            "v2ray",
            "v2rayN",
            "先起代理再起 Codex，避免 Codex 打开后连不上。",
            [
                ("启动", lambda: self._app_launch_v2ray(), "primary"),
                ("重新检测", lambda: self._app_detect_v2ray(), "ghost"),
            ],
        )

        quick = tk.Frame(body, bg=theme.c("bg"))
        quick.pack(fill="x", pady=(theme.px(4), theme.px(16)))
        Button(
            quick,
            theme,
            "一键启动：v2rayN → Codex",
            self._app_start_chain,
            kind="primary",
        ).pack(side="left")

        tk.Label(
            body,
            text="定时开关",
            bg=theme.c("bg"),
            fg=theme.c("text_2"),
            font=theme.font("small_strong"),
            anchor="w",
        ).pack(fill="x", pady=(0, theme.px(8)))

        schedule_row = tk.Frame(body, bg=theme.c("bg"))
        schedule_row.pack(fill="x")
        Button(
            schedule_row,
            theme,
            "新建「启动 Codex」任务",
            lambda: self.new_lifecycle_task("launch"),
        ).pack(side="left")
        Button(
            schedule_row,
            theme,
            "新建「关闭 Codex」任务",
            lambda: self.new_lifecycle_task("close"),
        ).pack(side="left", padx=(theme.px(8), 0))

        self._build_topmost_card(body)

    def _build_topmost_card(self, parent: tk.Frame) -> None:
        """「点了没反应」的排查入口。

        鼠标能动能点别处、就是点不动某个窗口，十次有九次是某个置顶窗口挡在
        中间——它自己没画出来，点击却全被它吃掉。这里把嫌疑人列出来，一键取消
        置顶，比让用户去任务管理器里猜强。
        """

        theme = self.theme
        outer, body = card(parent, theme, "surface")
        outer.pack(fill="x", pady=(theme.px(16), 0))
        pad = theme.px(20)

        head = tk.Frame(body, bg=theme.c("surface"))
        head.pack(fill="x", padx=pad, pady=(pad, 0))
        tk.Label(
            head,
            text="窗口抢点击",
            bg=theme.c("surface"),
            fg=theme.c("text"),
            font=theme.font("title"),
            anchor="w",
        ).pack(side="left")
        self.topmost_status = tk.Label(
            head,
            text="未检查",
            bg=theme.c("surface"),
            fg=theme.c("text_3"),
            font=theme.font("small"),
            anchor="w",
        )
        self.topmost_status.pack(side="left", padx=(theme.px(12), 0))
        self.topmost_button = Button(
            head, theme, "检查", self._topmost_action, kind="ghost", size="sm"
        )
        self.topmost_button.pack(side="right")

        self.topmost_hint = tk.Label(
            body,
            text="点不动某个窗口时先查这里：置顶的窗口即使没画出来，也会把点击全吃掉。",
            bg=theme.c("surface"),
            fg=theme.c("text_3"),
            font=theme.font("small"),
            anchor="w",
            justify="left",
            wraplength=theme.px(620),
        )
        self.topmost_hint.pack(fill="x", padx=pad, pady=(theme.px(8), pad))

    def _app_card(
        self,
        parent: tk.Frame,
        key: str,
        title: str,
        hint: str,
        actions: list[tuple[str, Callable[[], None], str]],
    ) -> None:
        theme = self.theme
        outer, body = card(parent, theme, "surface")
        outer.pack(fill="x", pady=(theme.px(12), 0))
        pad = theme.px(20)

        head = tk.Frame(body, bg=theme.c("surface"))
        head.pack(fill="x", padx=pad, pady=(pad, 0))
        tk.Label(
            head,
            text=title,
            bg=theme.c("surface"),
            fg=theme.c("text"),
            font=theme.font("title"),
            anchor="w",
        ).pack(side="left")
        status = tk.Label(
            head,
            text="—",
            bg=theme.c("surface"),
            fg=theme.c("text_3"),
            font=theme.font("small"),
            anchor="w",
        )
        status.pack(side="left", padx=(theme.px(12), 0))
        buttons = {}
        for text, command, kind in reversed(actions):
            button = Button(head, theme, text, command, kind=kind, size="sm")
            button.pack(side="right", padx=(theme.px(6), 0))
            buttons[text] = button

        path = tk.Label(
            body,
            text=hint,
            bg=theme.c("surface"),
            fg=theme.c("text_3"),
            font=theme.font("small"),
            anchor="w",
            justify="left",
            wraplength=theme.px(620),
        )
        path.pack(fill="x", padx=pad, pady=(theme.px(8), pad))
        self.app_cards[key] = {"status": status, "path": path, "hint": hint, "buttons": buttons}

    def _refresh_apps(self) -> None:
        if not hasattr(self, "app_cards") or not self.app_cards:
            return
        theme = self.theme
        settings = self.store.settings()
        tones = {"运行中": "success", "在后台": "warning", "未运行": "text_3"}
        try:
            codex = apps_module.codex_app(settings)
            status, tone = codex.presence()
            card = self.app_cards.get("codex")
            if card:
                card["status"].configure(text=status, fg=theme.tone(tone))
                button = card["buttons"]["启动"]
                caption = ("正在连接…" if self._opening_target else "启动" if status == "未运行"
                           else "恢复窗口" if status in ("在后台", "已最小化") else "切到前台")
                button.set_text(caption)
                button.set_enabled(not self._opening_target)
                hint = card["hint"]
                if "被遮挡" in status:
                    # 被挡住时识别和写入都还能用（走离屏渲染），只是用户的点击
                    # 会落到挡着它的那个程序上。说清楚，别让人以为程序坏了。
                    hint = "其他窗口遮挡了目标区域，执行时将尝试前置并核对点击位置。"
                card["path"].configure(text=f"{hint}   {codex.launch_target()}")

            path = str(settings.get("v2ray_path") or "")
            v2ray = apps_module.v2ray_app(settings)
            status = v2ray.status()
            if not path and status != "未运行":
                status = f"{status} · 未绑定"
            card = self.app_cards.get("v2ray")
            if card:
                card["status"].configure(text=status, fg=theme.tone(tones.get(status.split(" ")[0], "text_3")))
                card["path"].configure(
                    text=f"{path}" if path else "还没有绑定路径，点「重新检测」自动找，或到设置里手填。"
                )
            if path and self.v2ray_path_var.get() != path:
                self.v2ray_path_var.set(path)
        except Exception as exc:
            self._set_status(f"读取应用状态失败：{friendly_error(exc)}")

    # -- 应用动作 ------------------------------------------------------

    def _app_worker(self, label: str, worker: Callable[[], str], foreground: bool = False) -> None:
        """启动/关闭可能要几秒，放到后台线程，结果通过事件队列回到界面。"""

        if foreground:
            if self._opening_target or self._hidden_for_action:
                self._set_status("正在执行窗口操作，请稍候。")
                return
            self._opening_target = True
            self.log("info", f"{label} · 开始查找主窗口")
            self._refresh_apps()
            # 主窗口若置顶会挡住目标，用户切回 CueRelay 时恢复置顶偏好。
            if self.root.winfo_viewable():
                self._restore_pin = True
                self.root.attributes("-topmost", False)
                self.root.lower()
        self._set_status(f"{label}…")

        def run() -> None:
            result = "foreground" if foreground else None
            try:
                message = worker()
                self.emit("log", ("success", message or f"{label}完成"))
            except Exception as exc:
                if foreground:
                    result = "foreground_failed"
                self.emit("log", ("error", f"{label}失败：{friendly_error(exc)}"))
            finally:
                self.emit("apps", result)

        threading.Thread(target=run, daemon=True).start()

    def _app_launch_codex(self) -> None:
        def worker() -> str:
            spec = apps_module.codex_app(self.store.settings(), self.log_async)
            window = spec.ensure_visible()
            if window is None:
                raise RuntimeError("没能把 Codex 拉到前台")
            healthy, reason = spec.wait_healthy(int(window["hwnd"]))
            if not healthy:
                raise RuntimeError(f"已找到 Codex，窗口未就绪：{reason}")
            return "Codex 已在前台"

        self._app_worker("启动或恢复 Codex", worker, foreground=True)

    def _app_close_codex(self) -> None:
        def worker() -> str:
            spec = apps_module.codex_app(self.store.settings(), self.log_async)
            if spec.status() == "未运行":
                return "Codex 本来就没有运行"
            if not spec.close(force=True):
                raise RuntimeError("进程还在运行")
            return "Codex 已关闭"

        self._app_worker("关闭 Codex", worker)

    # -- 置顶窗口排查 --------------------------------------------------

    def _topmost_action(self) -> None:
        """同一个按钮两种意思：查出过嫌疑人就直接修，否则先查。"""

        self._scan_topmost(repair=bool(self._topmost_pending))

    def _scan_topmost(self, repair: bool = False) -> None:
        """扫一遍谁压在最上面；repair=True 时顺手把它们拉下来。

        扫窗口要开进程句柄（取进程名），几十个窗口加起来不是零成本，所以放
        后台线程。界面线程只负责渲染结果。
        """

        if self._topmost_busy:
            return
        self._topmost_busy = True
        try:
            self.topmost_status.configure(text="检查中…", fg=self.theme.c("text_3"))
            self.topmost_button.set_enabled(False)
        except tk.TclError:
            self._topmost_busy = False
            return

        def worker() -> None:
            payload: dict[str, Any] = {"repair": repair, "before": [], "after": [], "changed": []}
            try:
                payload["before"] = winapi.topmost_windows(exclude_pid=os.getpid())
                if repair:
                    for item in payload["before"]:
                        # 逐个修，别用 repair_topmost()：那个会自己再扫一遍，
                        # 而我们手上的名单已经够新了。
                        if winapi.repair_window(item["hwnd"]).get("topmost"):
                            payload["changed"].append(item)
                    payload["after"] = winapi.topmost_windows(exclude_pid=os.getpid())
                else:
                    payload["after"] = payload["before"]
            except Exception as exc:
                payload["error"] = friendly_error(exc)
            self.emit("topmost", payload)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_topmost_scan(self, payload: dict[str, Any]) -> None:
        self._topmost_busy = False
        theme = self.theme
        error = payload.get("error")
        if error:
            self._topmost_pending = []
            self.topmost_status.configure(text="检查失败", fg=theme.tone("danger"))
            self.topmost_hint.configure(text=str(error))
            self.topmost_button.set_text("重试")
            self.topmost_button.set_enabled(True)
            return

        before = list(payload.get("before") or [])
        after = list(payload.get("after") or [])
        changed = list(payload.get("changed") or [])
        repaired = bool(payload.get("repair"))
        # 剩下的嫌疑人决定按钮下一步是什么意思。
        self._topmost_pending = after

        for item in changed:
            self.log(
                "success",
                f"已取消置顶：{item.get('process_name') or '未知进程'}"
                f"（{item.get('title') or item.get('class_name') or '无标题'}）",
            )

        if after:
            # 还剩没修的（或者只是检查完还没动手）：把嫌疑人报出来。
            names = []
            for item in after[:3]:
                label = item.get("process_name") or item.get("class_name") or "未知"
                title = str(item.get("title") or "").strip()
                if title:
                    label = f"{label}「{title}」"
                if item.get("tool"):
                    # 浮窗是用户自己装的工具（取词条、便签、悬浮球），提醒一句，
                    # 免得把有用的东西一起关掉。
                    label += "（浮窗）"
                names.append(label)
            more = f" 等 {len(after)} 个" if len(after) > 3 else ""
            self.topmost_status.configure(
                text=f"{len(after)} 个置顶" if not repaired else f"还剩 {len(after)} 个",
                fg=theme.tone("warning"),
            )
            self.topmost_hint.configure(
                text="设了「总在最前」的是：" + "、".join(names) + more + "。它们会挡住下面的点击。"
            )
            self.topmost_button.set_text("全部取消置顶")
            self.topmost_button.set_enabled(True)
            return

        if repaired:
            count = len(changed)
            self.topmost_status.configure(
                text=f"已修复 {count} 个" if count else "本来就正常",
                fg=theme.tone("success") if count else theme.c("text_3"),
            )
            self.topmost_hint.configure(
                text="已经把置顶撤掉了，现在再点点不动的那个窗口试试。"
                if count
                else "没有窗口设了「总在最前」，点击不会被谁截走。"
            )
            self.topmost_button.set_text("再查一次")
        else:
            self.topmost_status.configure(text="正常", fg=theme.tone("success"))
            self.topmost_hint.configure(text="没有窗口设了「总在最前」，点击不会被谁截走。")
            self.topmost_button.set_text("再查一次")
        self.topmost_button.set_enabled(True)

    def _app_launch_v2ray(self) -> None:
        def worker() -> str:
            ok, message = apps_module.ensure_proxy(self.store.settings(), self.log_async)
            if not ok:
                raise RuntimeError(message)
            return message

        self._app_worker("启动 v2rayN", worker)

    def _app_start_chain(self) -> None:
        def worker() -> str:
            window = apps_module.start_codex(self.store.settings(), self.log_async)
            if window is None:
                raise RuntimeError("Codex 没能起来")
            health = window.get("health") or {}
            if not health.get("ok", True):
                raise RuntimeError(f"Codex 窗口无响应：{health.get('reason') or '原因不明'}")
            return "v2rayN 与 Codex 都已就绪"

        self._app_worker("一键启动", worker, foreground=True)

    def _app_detect_v2ray(self) -> None:
        def worker() -> str:
            path = apps_module.detect_v2ray_path()
            if not path:
                raise RuntimeError("没找到 v2rayN.exe，请到设置里手动指定")
            self.store.update_settings(v2ray_path=path)
            return f"已绑定 v2rayN：{path}"

        self._app_worker("检测 v2rayN", worker)

    def log_async(self, level: str, message: str) -> None:
        """后台线程里记日志，走事件队列，不直接碰 Tk。"""

        self.emit("log", (level, message))

    def _autodetect_v2ray(self) -> None:
        """启动时自动绑定 v2rayN。找不到就安静地算了，用户还能手填。"""

        try:
            path = apps_module.detect_v2ray_path()
        except Exception:
            return
        if not path:
            return
        self.store.update_settings(v2ray_path=path)
        self.emit("log", ("info", f"已自动绑定 v2rayN：{path}"))
        self.emit("apps", None)

    def new_lifecycle_task(self, kind: str) -> None:
        """从「应用」页直接建一个定时开关任务。"""

        if not self._begin_prefilled_task():
            return
        self.draft["kind"] = kind
        self.draft["name"] = "启动 Codex" if kind == "launch" else "关闭 Codex"
        self.draft["schedule"] = "daily"
        self._sync_editor_from_draft()
        self._baseline = ()
        self.editor_title.configure(text="新建任务")
        self.delete_button.set_enabled(False)
        self.editor_state.configure(text="", fg=self.theme.c("text_3"))
        self._apply_selection()
        self.show_view("tasks")
        self._set_status(f"新建：{self.draft['name']}，设好时间后保存")

    # ------------------------------------------------------------------
    # 编辑区
    # ------------------------------------------------------------------

    def _build_editor(self, parent: tk.Frame) -> None:
        theme = self.theme
        pad = theme.px(20)
        outer, body = card(parent, theme, "surface")
        outer.pack(fill="x")

        head = tk.Frame(body, bg=theme.c("surface"))
        head.pack(fill="x", padx=pad, pady=(pad, theme.px(16)))
        self.editor_title = tk.Label(
            head,
            text="新建任务",
            bg=theme.c("surface"),
            fg=theme.c("text"),
            font=theme.font("title"),
            anchor="w",
        )
        self.editor_title.pack(side="left")
        Switch(head, theme, "启用", self.enabled_var, bg_key="surface").pack(side="right")

        # 类型决定下面出现哪些字段：发送提示词要写内容、选发送方式；开关应用不需要。
        Segmented(body, theme, KIND_OPTIONS, self.kind_var, self._on_kind_change).pack(
            fill="x", padx=pad, pady=(0, theme.px(14))
        )

        self.name_field = Field(body, theme, "名称", self.name_var)
        self.name_field.pack(fill="x", padx=pad)

        # 只属于「发送提示词」的字段各自装进一个分组。开关类任务把分组整块收起，
        # 剩下的就是：类型 -> 名称 -> 计划，一屏看完。
        self.prompt_group = tk.Frame(body, bg=theme.c("surface"))
        self.prompt_group.pack(fill="x", after=self.name_field)

        # 提示词不再吃掉全部剩余高度：把计划、发送方式、目标对话留在首屏可见，
        # 用户一眼就能看完整条流程（写什么 -> 发到哪 -> 什么时候发 -> 怎么发）。
        self.prompt_area = TextArea(
            self.prompt_group, theme, "提示词", height=5, hint=templates.HELP
        )
        self.prompt_area.pack(fill="x", padx=pad, pady=(theme.px(14), 0))

        # 「计划」和它的选项放同一行：单独占一行的组标题只是在吃高度。
        plan_head = tk.Frame(body, bg=theme.c("surface"))
        plan_head.pack(fill="x", padx=pad, pady=(theme.px(14), 0))
        tk.Label(
            plan_head,
            text="计划",
            bg=theme.c("surface"),
            fg=theme.c("text_2"),
            font=theme.font("small"),
            anchor="w",
        ).pack(side="left", padx=(0, theme.px(12)))
        self.schedule_segment = Segmented(
            plan_head, theme, SCHEDULE_OPTIONS, self.schedule_var, self._on_schedule_change
        )
        self.schedule_segment.pack(side="left", fill="x", expand=True)

        self.schedule_holder = tk.Frame(body, bg=theme.c("surface"))
        self.schedule_holder.pack(fill="x", padx=pad, pady=(theme.px(12), 0))

        # 时间、间隔、重试都在同一排：它们是同一件事的四个参数，拆成两排只会
        # 把表单撑出可视区，最后一行永远卡在底栏边缘。
        self.plan_row = tk.Frame(self.schedule_holder, bg=theme.c("surface"))
        self.plan_row.pack(fill="x")
        self.date_field = Field(self.plan_row, theme, "日期", self.date_var, width=4)
        self.date_field.pack(side="left", fill="x", expand=True)
        self.time_field = Field(self.plan_row, theme, "时间", self.time_var, width=4)
        self.time_field.pack(side="left", fill="x", expand=True, padx=(theme.px(12), 0))
        self.interval_field = Field(self.plan_row, theme, "间隔分钟", self.interval_var, width=4)
        self.retry_field = Field(
            self.plan_row, theme, "重试次数", self.retry_var, hint="0 = 不重试", width=4
        )
        self.retry_delay_field = Field(
            self.plan_row, theme, "重试间隔", self.retry_delay_var, hint="秒", width=4
        )
        for widget in (self.retry_field, self.retry_delay_field):
            widget.pack(side="left", fill="x", expand=True, padx=(theme.px(12), 0))

        self.send_group = tk.Frame(body, bg=theme.c("surface"))
        self.send_group.pack(fill="x", after=self.schedule_holder)

        send_row = tk.Frame(self.send_group, bg=theme.c("surface"))
        send_row.pack(fill="x", padx=pad, pady=(theme.px(14), 0))

        send_left = tk.Frame(send_row, bg=theme.c("surface"))
        send_left.pack(side="left", fill="x", expand=True)
        tk.Label(
            send_left,
            text="发送方式",
            bg=theme.c("surface"),
            fg=theme.c("text_2"),
            font=theme.font("small"),
            anchor="w",
        ).pack(fill="x", pady=(0, theme.px(6)))
        Segmented(send_left, theme, ACTION_OPTIONS, self.action_var).pack(fill="x")

        # 目标对话和发送方式并排：一个说怎么发，一个说发到哪，本来就是一组。
        self.conversation_field = Field(
            send_row,
            theme,
            "目标对话",
            self.conversation_var,
            placeholder="留空则发送到当前对话",
        )
        self.conversation_field.pack(side="left", fill="x", expand=True, padx=(theme.px(12), 0))

        # 卡片底部留白：最后一行紧贴边框会让人以为下面还有内容被裁掉了。
        tk.Frame(body, bg=theme.c("surface"), height=pad).pack(fill="x")

        self._on_schedule_change(self.schedule_var.get())
        self._on_kind_change(self.kind_var.get())

    def _on_kind_change(self, value: str) -> None:
        """开关类任务不需要提示词、发送方式和目标对话，把这两组整块收起。"""

        lifecycle = value in ("launch", "close")
        for group in (self.prompt_group, self.send_group):
            try:
                if lifecycle:
                    group.pack_forget()
            except tk.TclError:
                pass
        if not lifecycle:
            # 收起再放回时 pack 会排到末尾，用 after= 摆回原来的位置。
            self.prompt_group.pack(fill="x", after=self.name_field)
            self.send_group.pack(fill="x", after=self.schedule_holder)
        # 收起后最后一排是日期/时间，卡片底部要靠它自己留出内边距。
        pad = self.theme.px(20)
        try:
            self.schedule_holder.pack_configure(pady=(self.theme.px(10), pad if lifecycle else 0))
        except tk.TclError:
            pass

    def _on_schedule_change(self, value: str) -> None:
        """单次/每天显示日期时间，间隔显示分钟数；重试那两格两种模式都在。"""

        try:
            if value == "interval":
                self.date_field.pack_forget()
                self.time_field.pack_forget()
                self.interval_field.pack(
                    side="left", fill="x", expand=True, before=self.retry_field
                )
            else:
                self.interval_field.pack_forget()
                self.date_field.pack(side="left", fill="x", expand=True, before=self.retry_field)
                self.time_field.pack(
                    side="left", fill="x", expand=True, padx=(self.theme.px(12), 0),
                    before=self.retry_field,
                )
        except (AttributeError, tk.TclError):
            pass

    # ------------------------------------------------------------------
    # 日志视图
    # ------------------------------------------------------------------

    def _build_log_view(self, parent: tk.Frame) -> None:
        theme = self.theme
        self._page_header(
            parent,
            "日志",
            "",
            (("清空", self._clear_current, "ghost"), ("打开日志文件", self._open_log_file, "ghost")),
        )

        # 模式切换和级别筛选放同一行：它们都是"看哪一段"，分成两行只是把
        # 内容区又压低一截。
        mode_row = tk.Frame(parent, bg=theme.c("bg"))
        mode_row.pack(fill="x", pady=(0, theme.px(12)))
        Segmented(mode_row, theme, LOG_MODE_OPTIONS, self.log_mode_var, self._on_log_mode).pack(side="left")
        self.log_filter_seg = Segmented(
            mode_row, theme, FILTER_OPTIONS, self.log_filter_var, self._on_log_filter
        )
        self.log_filter_seg.pack(side="right")

        # 两个面板交替显示。日志是"这一次跑了什么"，记录是"每条任务最后怎么样"，
        # 内容不同但都是"回头看"，放在同一个视图里用一段切换最省位置。
        self.log_panel = tk.Frame(parent, bg=theme.c("bg"))
        self.history_panel = tk.Frame(parent, bg=theme.c("bg"))

        outer, inner = card(self.log_panel, theme, "surface")
        outer.pack(fill="both", expand=True)
        self.log_text = tk.Text(
            inner,
            wrap="word",
            relief="flat",
            bd=0,
            highlightthickness=0,
            bg=theme.c("surface"),
            fg=theme.c("text_2"),
            insertbackground=theme.c("text"),
            font=theme.font("mono"),
            padx=theme.px(14),
            pady=theme.px(12),
            spacing1=theme.px(2),
            spacing3=theme.px(2),
            state="disabled",
        )
        self.log_scrollbar = add_text_scrollbar(self.log_text)
        self.log_text.pack(fill="both", expand=True, padx=1, pady=1)
        for level, color in (
            ("info", theme.c("text_2")),
            ("success", theme.c("success")),
            ("warning", theme.c("warning")),
            ("error", theme.c("danger")),
            ("time", theme.c("text_3")),
        ):
            self.log_text.tag_configure(level, foreground=color)

        outer, inner = card(self.history_panel, theme, "surface")
        outer.pack(fill="both", expand=True)
        self.history_scroll = ScrollArea(inner, theme, "surface")
        self.history_scroll.pack(fill="both", expand=True, padx=theme.px(6), pady=theme.px(6))
        self.history_body = self.history_scroll.body

        self._on_log_mode(self.log_mode_var.get())

    def _on_log_mode(self, value: str) -> None:
        self._log_mode = value
        if not hasattr(self, "log_panel"):
            return
        # 级别筛选只对运行日志有意义，切到执行记录就收起来，别留一个按了没用的控件。
        try:
            if value == "history":
                self.log_filter_seg.pack_forget()
            elif not self.log_filter_seg.winfo_manager():
                self.log_filter_seg.pack(side="right")
        except tk.TclError:
            pass
        if value == "history":
            self.log_panel.pack_forget()
            self.history_panel.pack(fill="both", expand=True)
            self._render_history()
        else:
            self.history_panel.pack_forget()
            self.log_panel.pack(fill="both", expand=True)
            self._render_log()

    def _render_history(self) -> None:
        if not hasattr(self, "history_body"):
            return
        theme = self.theme
        for child in self.history_body.winfo_children():
            child.destroy()

        items = self.store.history(limit=120)
        if not items:
            tk.Label(
                self.history_body,
                text="还没有执行记录。任务跑过一次之后，结果会留在这里。",
                bg=theme.c("surface"),
                fg=theme.c("text_3"),
                font=theme.font("small"),
                anchor="w",
            ).pack(fill="x", padx=theme.px(12), pady=theme.px(14))
            return

        for entry in items:
            row = tk.Frame(self.history_body, bg=theme.c("surface"))
            row.pack(fill="x", padx=theme.px(12), pady=theme.px(5))

            stamp = parse_datetime(entry.get("at"))
            when = config.format_short_datetime(stamp, "")
            tk.Label(
                row,
                text=when,
                bg=theme.c("surface"),
                fg=theme.c("text_3"),
                font=theme.font("mono"),
                width=14,
                anchor="w",
            ).pack(side="left")

            ok = bool(entry.get("ok"))
            tk.Label(
                row,
                text="成功" if ok else "失败",
                bg=theme.c("surface"),
                fg=theme.c("success") if ok else theme.c("danger"),
                font=theme.font("small_strong"),
                width=5,
                anchor="w",
            ).pack(side="left")

            name = str(entry.get("task_name") or "未命名任务")
            attempt = int(entry.get("attempt") or 0)
            if attempt:
                name = f"{name}（重试 {attempt}）"
            detail = str(entry.get("message") or "")
            duration = int(entry.get("duration_ms") or 0) / 1000.0
            tail = f"{name} · {duration:.1f}s" + (f" · {detail}" if detail else "")
            tk.Label(
                row,
                text=_clip(tail, 90),
                bg=theme.c("surface"),
                fg=theme.c("text_2") if ok else theme.c("danger"),
                font=theme.font("small"),
                anchor="w",
                justify="left",
            ).pack(side="left", fill="x", expand=True)

    def _clear_current(self) -> None:
        if self._log_mode == "history":
            if not self.store.history():
                return
            if not messagebox.askyesno("清空记录", "确定清空全部执行记录吗？", parent=self.root):
                return
            self.store.clear_history()
            self._render_history()
            self._set_status("已清空执行记录")
            return
        self._clear_log()

    def _on_log_filter(self, value: str) -> None:
        self._log_filter = value
        self._render_log()

    def _render_log(self) -> None:
        if not hasattr(self, "log_text"):
            return
        try:
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", "end")
            for level, line in self._log_lines:
                if self._log_filter != "all" and level != self._log_filter:
                    continue
                self.log_text.insert("end", line + "\n", level)
            self.log_text.configure(state="disabled")
            self.log_text.see("end")
        except tk.TclError:
            pass

    def _clear_log(self) -> None:
        self._log_lines.clear()
        self._render_log()

    def _open_log_file(self) -> None:
        try:
            if config.LOG_PATH.exists():
                os.startfile(str(config.LOG_PATH))  # type: ignore[attr-defined]
            else:
                os.startfile(str(config.BASE_DIR))  # type: ignore[attr-defined]
        except Exception as exc:
            self._set_status(f"无法打开日志：{friendly_error(exc)}")

    # ------------------------------------------------------------------
    # 设置视图
    # ------------------------------------------------------------------

    def _settings_card(self, parent: tk.Frame, title: str) -> tk.Frame:
        theme = self.theme
        outer, body = card(parent, theme, "surface")
        outer.pack(fill="x", pady=(0, theme.px(12)))
        tk.Label(
            body,
            text=title,
            bg=theme.c("surface"),
            fg=theme.c("text"),
            font=theme.font("section"),
            anchor="w",
        ).pack(fill="x", padx=theme.px(20), pady=(theme.px(16), theme.px(12)))
        return body

    def _build_settings_view(self, parent: tk.Frame) -> None:
        theme = self.theme
        self._page_header(parent, "设置")

        scroll = ScrollArea(parent, theme, "bg")
        scroll.pack(fill="both", expand=True)
        self.settings_scroll = scroll
        body = scroll.body

        # 目标应用
        card_body = self._settings_card(body, "目标应用")
        inner = tk.Frame(card_body, bg=theme.c("surface"))
        inner.pack(fill="x", padx=theme.px(20), pady=(0, theme.px(18)))
        keywords_field = Field(
            inner,
            theme,
            "窗口关键词",
            self.keywords_var,
            hint="逗号分隔，匹配标题或进程名",
        )
        keywords_field.pack(fill="x")
        keywords_field.entry.bind("<FocusOut>", lambda _event: self._save_keywords())
        row = tk.Frame(inner, bg=theme.c("surface"))
        row.pack(fill="x", pady=(theme.px(12), 0))
        tk.Label(
            row,
            textvariable=self.target_var,
            bg=theme.c("surface"),
            fg=theme.c("text_2"),
            font=theme.font("small"),
            anchor="w",
        ).pack(side="left")
        Button(row, theme, "识别目标窗口", self.detect_target, kind="ghost", size="sm").pack(side="right")

        Switch(
            inner,
            theme,
            "执行前自动拉起目标应用",
            self.auto_launch_var,
            command=self._save_auto_launch,
            bg_key="surface",
        ).pack(fill="x", pady=(theme.px(14), 0))

        # 代理与启动
        card_body = self._settings_card(body, "启动与代理")
        inner = tk.Frame(card_body, bg=theme.c("surface"))
        inner.pack(fill="x", padx=theme.px(20), pady=(0, theme.px(18)))

        v2ray_field = Field(
            inner,
            theme,
            "v2rayN 路径",
            self.v2ray_path_var,
            hint="留空自动探测；管理员权限的 v2rayN 需手填",
        )
        v2ray_field.pack(fill="x")
        v2ray_field.entry.bind("<FocusOut>", lambda _event: self._save_v2ray_path())
        row = tk.Frame(inner, bg=theme.c("surface"))
        row.pack(fill="x", pady=(theme.px(10), 0))
        Button(row, theme, "自动检测", self._app_detect_v2ray, kind="ghost", size="sm").pack(side="left")
        Button(row, theme, "打开所在文件夹", self._open_v2ray_folder, kind="ghost", size="sm").pack(
            side="left", padx=(theme.px(8), 0)
        )
        Switch(
            inner,
            theme,
            "启动 Codex 前先确保 v2rayN 已运行",
            self.launch_v2ray_var,
            command=self._save_launch_v2ray,
            bg_key="surface",
        ).pack(fill="x", pady=(theme.px(14), 0))
        Switch(
            inner,
            theme,
            "开机自动启动 CueRelay",
            self.autostart_var,
            command=self._save_autostart,
            bg_key="surface",
        ).pack(fill="x", pady=(theme.px(10), 0))
        Switch(
            inner,
            theme,
            f"{HOTKEY_LABEL} 全局唤出",
            self.hotkey_var,
            command=self._save_hotkey,
            bg_key="surface",
        ).pack(fill="x", pady=(theme.px(14), 0))

        # 托盘与关闭
        card_body = self._settings_card(body, "托盘与关闭")
        inner = tk.Frame(card_body, bg=theme.c("surface"))
        inner.pack(fill="x", padx=theme.px(20), pady=(0, theme.px(18)))
        Switch(
            inner,
            theme,
            "显示托盘图标",
            self.tray_var,
            command=self._save_tray,
            bg_key="surface",
        ).pack(fill="x")
        tk.Label(
            inner,
            text="关掉之后窗口只能留在任务栏，「收进托盘」会退化成退出。",
            bg=theme.c("surface"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="w",
        ).pack(fill="x", pady=(theme.px(5), 0))
        tk.Label(
            inner,
            text="关闭窗口时",
            bg=theme.c("surface"),
            fg=theme.c("text_2"),
            font=theme.font("small"),
            anchor="w",
        ).pack(fill="x", pady=(theme.px(16), theme.px(6)))
        Segmented(
            inner,
            theme,
            [(key, CLOSE_ACTION_LABELS[key]) for key in CLOSE_ACTIONS],
            self.close_action_var,
            command=lambda _value: self._save_close_action(),
        ).pack(fill="x")
        Switch(
            inner,
            theme,
            "最小化时也收进托盘",
            self.minimize_tray_var,
            command=self._save_minimize_tray,
            bg_key="surface",
        ).pack(fill="x", pady=(theme.px(16), 0))
        Switch(
            inner,
            theme,
            "开机启动时不显示窗口",
            self.start_hidden_var,
            command=self._save_start_hidden,
            bg_key="surface",
        ).pack(fill="x", pady=(theme.px(10), 0))
        tk.Label(
            inner,
            text="配合上面的开机自启使用：开机后只留托盘图标，定时任务照常执行。",
            bg=theme.c("surface"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="w",
        ).pack(fill="x", pady=(theme.px(5), 0))

        # 识别与校准
        card_body = self._settings_card(body, "识别与校准")
        inner = tk.Frame(card_body, bg=theme.c("surface"))
        inner.pack(fill="x", padx=theme.px(20), pady=(0, theme.px(18)))
        tk.Label(
            inner,
            text="执行时优先实时识别输入框与发送按钮，识别失败才使用下面保存的位置。",
            bg=theme.c("surface"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="w",
            justify="left",
            wraplength=theme.px(620),
        ).pack(fill="x")
        Button(inner, theme, "自动识别并预览", self.calibrate, kind="primary").pack(
            anchor="w", pady=(theme.px(12), theme.px(6))
        )
        tk.Label(
            inner,
            textvariable=self.calibrated_var,
            bg=theme.c("surface"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="w",
        ).pack(fill="x", pady=(0, theme.px(12)))

        anchors = tk.Frame(inner, bg=theme.c("surface"))
        anchors.pack(fill="x")
        for key, text in (("composer", "输入框"), ("send", "发送按钮"), ("search", "对话搜索")):
            line = tk.Frame(anchors, bg=theme.c("surface"))
            line.pack(fill="x", pady=(0, theme.px(6)))
            tk.Label(
                line,
                text=text,
                bg=theme.c("surface"),
                fg=theme.c("text_2"),
                font=theme.font("small"),
                width=8,
                anchor="w",
            ).pack(side="left")
            tk.Label(
                line,
                textvariable=self.anchor_vars[key],
                bg=theme.c("surface"),
                fg=theme.c("text_3"),
                font=theme.font("small"),
                anchor="w",
            ).pack(side="left")
            Button(
                line,
                theme,
                "手动指定",
                lambda k=key: self.manual_anchor(k),
                kind="subtle",
                size="sm",
            ).pack(side="right")

        switches = tk.Frame(inner, bg=theme.c("surface"))
        switches.pack(fill="x", pady=(theme.px(10), 0))
        for text, variable, command in (
            ("执行时显示识别框线", self.overlay_var, self._save_recognition),
            ("执行时重新识别界面", self.recognition_var, self._save_recognition),
            ("校验粘贴结果", self.verify_paste_var, self._save_recognition),
            ("校验发送结果", self.verify_send_var, self._save_recognition),
            ("对话切换失败时中止", self.strict_var, self._save_recognition),
        ):
            Switch(switches, theme, text, variable, command=command, bg_key="surface").pack(
                anchor="w", pady=(0, theme.px(6))
            )

        # 目标窗口
        card_body = self._settings_card(body, "目标窗口")
        inner = tk.Frame(card_body, bg=theme.c("surface"))
        inner.pack(fill="x", padx=theme.px(20), pady=(0, theme.px(18)))
        tk.Label(
            inner,
            text="窗口可以是任意大小，识别会跟着走；锁定之后只操作这一个窗口。",
            bg=theme.c("surface"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="w",
            justify="left",
            wraplength=theme.px(620),
        ).pack(fill="x")
        tk.Label(
            inner,
            textvariable=self.lock_window_var,
            bg=theme.c("surface"),
            fg=theme.c("text_2"),
            font=theme.font("small"),
            anchor="w",
            justify="left",
            wraplength=theme.px(620),
        ).pack(fill="x", pady=(theme.px(10), theme.px(8)))
        lock_row = tk.Frame(inner, bg=theme.c("surface"))
        lock_row.pack(fill="x")
        Button(
            lock_row, theme, "锁定目标主窗口", self._lock_target_window, kind="subtle", size="sm"
        ).pack(side="left")
        Button(
            lock_row, theme, "取消锁定", self._clear_target_window, kind="ghost", size="sm"
        ).pack(side="left", padx=(theme.px(8), 0))
        Switch(
            inner,
            theme,
            "执行前把窗口调成固定大小",
            self.force_size_var,
            command=self._save_window_policy,
            bg_key="surface",
        ).pack(anchor="w", pady=(theme.px(14), theme.px(8)))
        size_field = Field(
            inner,
            theme,
            "尺寸",
            self.window_size_var,
            hint="1600x1000；留空或 max 表示最大化",
            placeholder="1600x1000",
        )
        size_field.pack(fill="x")
        size_field.entry.bind("<Return>", lambda _event: self._save_window_policy())
        size_field.entry.bind("<FocusOut>", lambda _event: self._save_window_policy())

        # 执行
        card_body = self._settings_card(body, "执行")
        inner = tk.Frame(card_body, bg=theme.c("surface"))
        inner.pack(fill="x", padx=theme.px(20), pady=(0, theme.px(18)))
        tk.Label(
            inner,
            text="步骤间隔",
            bg=theme.c("surface"),
            fg=theme.c("text_2"),
            font=theme.font("small"),
            anchor="w",
        ).pack(fill="x", pady=(0, theme.px(6)))
        Segmented(inner, theme, DELAY_OPTIONS, self.delay_var, lambda _v: self._save_delay()).pack(
            fill="x"
        )
        tk.Label(
            inner,
            text="界面慢时调大",
            bg=theme.c("surface"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="w",
        ).pack(fill="x", pady=(theme.px(6), theme.px(14)))
        Field(
            inner,
            theme,
            "补执行窗口（分钟）",
            self.catch_up_var,
            hint="超时就跳过本次",
        ).pack(fill="x")
        Button(inner, theme, "保存执行设置", self._save_execution, kind="ghost", size="sm").pack(
            anchor="w", pady=(theme.px(12), 0)
        )

        # 界面
        card_body = self._settings_card(body, "界面")
        inner = tk.Frame(card_body, bg=theme.c("surface"))
        inner.pack(fill="x", padx=theme.px(20), pady=(0, theme.px(18)))
        tk.Label(
            inner,
            text="主题",
            bg=theme.c("surface"),
            fg=theme.c("text_2"),
            font=theme.font("small"),
            anchor="w",
        ).pack(fill="x", pady=(0, theme.px(6)))
        Segmented(inner, theme, THEME_OPTIONS, self.theme_var, self._on_theme_change).pack(fill="x")
        Switch(
            inner,
            theme,
            "窗口置顶",
            self.topmost_var,
            command=self._toggle_topmost,
            bg_key="surface",
        ).pack(anchor="w", pady=(theme.px(14), 0))
        Switch(
            inner,
            theme,
            "执行前恢复目标窗口位置和大小",
            self.restore_var,
            command=self._save_execution,
            bg_key="surface",
        ).pack(anchor="w", pady=(theme.px(6), 0))

        # 数据
        card_body = self._settings_card(body, "数据")
        inner = tk.Frame(card_body, bg=theme.c("surface"))
        inner.pack(fill="x", padx=theme.px(20), pady=(0, theme.px(18)))
        tk.Label(
            inner,
            text=str(config.DATA_PATH),
            bg=theme.c("surface"),
            fg=theme.c("text_2"),
            font=theme.font("small"),
            anchor="w",
        ).pack(fill="x")
        Button(inner, theme, "打开所在文件夹", self._open_data_dir, kind="ghost", size="sm").pack(
            anchor="w", pady=(theme.px(10), 0)
        )

        tk.Label(
            body,
            text=f"CueRelay {config.APP_VERSION}",
            bg=theme.c("bg"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="w",
        ).pack(fill="x", pady=(theme.px(16), theme.px(8)))

    # ------------------------------------------------------------------
    # 视图切换
    # ------------------------------------------------------------------

    def show_view(self, key: str) -> None:
        if key not in self.views:
            return
        if self.view == "tasks" and key != "tasks":
            self._sync_draft_from_editor()
        self.view = key
        self._apply_view()

    def _apply_view(self) -> None:
        for key, frame in self.views.items():
            if key == self.view:
                frame.tkraise()
        theme = self.theme
        for key, parts in self.rail_items.items():
            active = key == self.view
            parts["frame"].configure(bg=theme.c("surface_3") if active else theme.c("bg"))
            parts["label"].configure(
                bg=theme.c("surface_3") if active else theme.c("bg"),
                fg=theme.c("text") if active else theme.c("text_2"),
                font=theme.font("strong") if active else theme.font("body"),
            )
            parts["bar"].configure(bg=theme.c("accent") if active else theme.c("bg"))
        if self.view == "apps":
            self._refresh_apps()
        elif self.view == "snippets":
            self.refresh_snippets()
        elif self.view == "chats":
            # 进页面就确保列表是新的：没读过就读，库变过就重读。
            # 读库是几十毫秒的本地 IO，让用户先看到一个空列表再自己去点"扫描"，
            # 只是把等待转嫁给了他。
            if not self._conversation_scanning and (
                not self._chats_loaded or codexdb.is_stale(self._library)
            ):
                self.scan_conversations()


    def _poll_apps(self) -> None:
        """应用页的状态会随外部变化（用户自己关掉、托盘恢复），定时刷一下。

        这里只保留一个定时器 id。以前每轮都往 _after_ids 里追加一个，
        跑一整天就是几万条永远不会被取消的字符串。
        """

        try:
            if self.view == "apps":
                self._refresh_apps()
            if self.root.winfo_viewable() and not self._hidden_for_action:
                self._refresh_target()
        except tk.TclError:
            return
        try:
            self._apps_poll_id = self.root.after(2500, self._poll_apps)
        except tk.TclError:
            return

    # ------------------------------------------------------------------
    # 任务列表
    # ------------------------------------------------------------------

    def refresh_tasks(self, force: bool = False) -> None:
        if not hasattr(self, "list_body"):
            return
        tasks = self.store.tasks()
        keyword = self.filter_var.get().strip().lower()
        if keyword:
            tasks = [
                task
                for task in tasks
                if keyword in str(task.get("name") or "").lower()
                or keyword in str(task.get("content") or "").lower()
            ]
        tasks.sort(key=self._sort_key)

        grouped = self._group_tasks(tasks)
        signature = tuple(
            (
                key,
                tuple(
                    (task.get("id"), task.get("name"), self._row_meta(task), content_snippet(task))
                    for task in items
                ),
            )
            for key, items in grouped
        )
        if not force and signature == self._list_signature:
            return
        self._list_signature = signature

        self._paint_tasks(grouped, keyword)

        total = len(self.store.tasks())
        self.count_var.set(f"{total} 个任务")
        self._apply_selection()
        # 任务数量变了，托盘提示跟着变。内容没变时 _update_tray_tip 自己会跳过。
        self._update_tray_tip()

    def _paint_tasks(self, grouped: list[tuple[str, list[dict[str, Any]]]], keyword: str) -> None:
        """把分组摆进控件池。

        池子里的控件只改文字和颜色，绝不销毁——这是"操作一下闪一下"的根治点。
        没用到的行 `grid_remove()` 摘掉布局，控件还留着，下次直接复用。
        """

        theme = self.theme
        self._row_widgets.clear()
        position = 0
        head_slot = 0
        row_slot = 0
        used_heads: list[tk.Widget] = []
        used_rows: list[tk.Widget] = []
        empty_shown = False

        if not grouped:
            empty = self._task_empty_parts()
            empty["label"].configure(
                text="没有匹配的任务" if keyword else "还没有任务",
                fg=theme.c("text_3"),
                bg=theme.c("bg"),
            )
            empty["frame"].configure(bg=theme.c("bg"))
            empty["frame"].grid(row=0, column=0, sticky="nsew", pady=theme.px(48))
            empty_shown = True

        for key, items in grouped:
            expanded = self._group_open_state(key)
            # 选中的任务不能藏在收起的分组里，否则看起来像被删掉了。
            if not expanded and any(str(task.get("id")) == self.selected_id for task in items):
                expanded = True

            head = self._group_head(head_slot)
            head_slot += 1
            self._update_group_head(head, key, len(items), expanded)
            head["frame"].grid(
                row=position, column=0, sticky="ew",
                padx=theme.px(4), pady=(theme.px(10), theme.px(4)),
            )
            used_heads.append(head["frame"])
            position += 1

            if not expanded:
                continue
            for task in items:
                parts = self._task_row(row_slot)
                row_slot += 1
                self._update_task_row(parts, task)
                parts["frame"].grid(row=position, column=0, sticky="ew", pady=(0, theme.px(1)))
                used_rows.append(parts["frame"])
                position += 1
                self._row_widgets[str(task.get("id"))] = parts

        self._recycle(self._task_heads, used_heads)
        self._recycle(self._task_rows, used_rows)
        if not empty_shown and self._task_empty is not None:
            try:
                self._task_empty["frame"].grid_remove()
            except tk.TclError:
                pass

    @staticmethod
    def _recycle(pool: list[dict[str, Any]], used: list[tk.Widget]) -> None:
        """把这一轮没用到的槽位摘掉布局，但留着控件本身。"""

        active = {id(widget) for widget in used}
        for parts in pool:
            widget = parts["frame"]
            if id(widget) not in active:
                try:
                    widget.grid_remove()
                except tk.TclError:
                    pass

    def _task_empty_parts(self) -> dict[str, Any]:
        if self._task_empty is None:
            theme = self.theme
            frame = tk.Frame(self.list_body, bg=theme.c("bg"))
            label = tk.Label(
                frame,
                text="",
                bg=theme.c("bg"),
                fg=theme.c("text_3"),
                font=theme.font("small"),
                anchor="center",
                justify="center",
            )
            label.pack(fill="x")
            self._task_empty = {"frame": frame, "label": label}
        return self._task_empty

    def _select_initial_task(self) -> bool:
        """打开窗口就落在第一个真实任务上。

        空白的「新建任务」表单看不出这个工具在做什么；载入一条真实任务，
        名称、提示词、计划、发送方式、目标对话一次全在首屏。
        """

        grouped = self._group_tasks(sorted(self.store.tasks(), key=self._sort_key))
        if not grouped:
            return False
        first = grouped[0][1][0]
        task = self.store.get(str(first.get("id")))
        if task is None:
            return False
        self.selected_id = str(task.get("id"))
        self._load_task(task)
        self._apply_selection()
        return True

    def _group_open_state(self, key: str) -> bool:
        if key in self._group_open:
            return self._group_open[key]
        return GROUP_DEFAULT_OPEN.get(key, True)

    def _toggle_group(self, key: str) -> None:
        self._group_open[key] = not self._group_open_state(key)
        self.refresh_tasks(force=True)

    def _group_tasks(self, tasks: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
        buckets: dict[str, list[dict[str, Any]]] = {}
        for task in tasks:
            buckets.setdefault(store_module.state_group(task), []).append(task)
        return [
            (key, buckets[key])
            for key, _label, _states in store_module.GROUP_ORDER
            if buckets.get(key)
        ]

    def _group_head(self, index: int) -> dict[str, Any]:
        while index >= len(self._task_heads):
            self._task_heads.append(self._create_group_head())
        return self._task_heads[index]

    def _create_group_head(self) -> dict[str, Any]:
        theme = self.theme
        frame = tk.Frame(self.list_body, bg=theme.c("bg"), cursor="hand2")

        # 收起画向右的三角，展开画向下的三角：一个符号说清可点，不用再加说明文字。
        caret = tk.Canvas(
            frame,
            width=theme.px(9),
            height=theme.px(9),
            bg=theme.c("bg"),
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        caret.pack(side="left", pady=(theme.px(4), 0))
        # 两种朝向都是三点多边形，只改坐标不重建图形，切分组时画布上不会闪。
        arrow = caret.create_polygon(0, 0, 0, 0, 0, 0, fill=theme.c("text_3"), outline="")

        label = tk.Label(
            frame,
            text="",
            bg=theme.c("bg"),
            fg=theme.c("text_2"),
            font=theme.font("small_strong"),
            anchor="w",
            cursor="hand2",
        )
        label.pack(side="left", padx=(theme.px(5), 0))

        count_label = tk.Label(
            frame,
            text="",
            bg=theme.c("bg"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="e",
            cursor="hand2",
        )
        count_label.pack(side="right")

        parts: dict[str, Any] = {
            "frame": frame,
            "caret": caret,
            "arrow": arrow,
            "label": label,
            "count": count_label,
            "key": "",
        }
        for widget in (frame, caret, label, count_label):
            widget.bind("<Button-1>", lambda _event, p=parts: self._toggle_group(p["key"]))
        return parts

    def _update_group_head(self, parts: dict[str, Any], key: str, count: int, expanded: bool) -> None:
        theme = self.theme
        parts["key"] = key
        background = theme.c("bg")
        parts["frame"].configure(bg=background)
        parts["label"].configure(
            text=store_module.group_label(key),
            bg=background,
            fg=theme.c("text_2"),
            font=theme.font("small_strong"),
        )
        parts["count"].configure(text=str(count), bg=background, fg=theme.c("text_3"))

        caret = parts["caret"]
        caret.configure(bg=background)
        if expanded:
            caret.coords(
                parts["arrow"],
                1, 2, theme.px(7), 2, theme.px(4), theme.px(7),
            )
        else:
            caret.coords(
                parts["arrow"],
                2, 1, 2, theme.px(7), theme.px(7), theme.px(4),
            )
        caret.itemconfigure(parts["arrow"], fill=theme.c("text_3"))

    @staticmethod
    def _sort_key(task: dict[str, Any]) -> tuple:
        next_run = parse_datetime(task.get("next_run")) or _dt.datetime.max
        return (0 if task.get("enabled") else 1, next_run, str(task.get("name") or ""))

    @staticmethod
    def _row_meta(task: dict[str, Any]) -> str:
        """行右侧的短标签。

        在「失败」分组里每条都写一遍「失败」是废话，改成失败发生的时间；
        其它状态照旧显示计划时间。
        """

        if task_state(task) == "failed":
            stamp = parse_datetime(task.get("last_run"))
            # 失败行右边写的是"什么时候失败的"。没有记录就写「失败」——空着
            # 会让这一行看起来只填了一半。
            return config.format_short_datetime(stamp) if stamp is not None else "失败"
        return next_run_text(task)

    def _task_row(self, index: int) -> dict[str, Any]:
        while index >= len(self._task_rows):
            self._task_rows.append(self._create_task_row())
        return self._task_rows[index]

    def _create_task_row(self) -> dict[str, Any]:
        theme = self.theme
        frame = tk.Frame(self.list_body, bg=theme.c("bg"), cursor="hand2")

        bar = tk.Frame(frame, bg=theme.c("bg"), width=theme.px(3))
        bar.pack(side="left", fill="y")

        content = tk.Frame(frame, bg=theme.c("bg"))
        content.pack(
            side="left", fill="both", expand=True,
            padx=(theme.px(11), theme.px(6)), pady=theme.px(8),
        )

        name_row = tk.Frame(content, bg=theme.c("bg"))
        name_row.pack(fill="x")
        dot = tk.Canvas(
            name_row,
            width=theme.px(7),
            height=theme.px(7),
            bg=theme.c("bg"),
            highlightthickness=0,
            bd=0,
        )
        oval = dot.create_oval(
            0, 0, theme.px(6), theme.px(6), fill=theme.c("text_3"), outline="",
        )
        dot.pack(side="left", pady=(theme.px(5), 0))

        name_label = tk.Label(
            name_row,
            text="",
            bg=theme.c("bg"),
            fg=theme.c("text"),
            font=theme.font("strong"),
            anchor="w",
        )
        name_label.pack(side="left", padx=(theme.px(7), 0))

        meta_label = tk.Label(
            name_row,
            text="",
            bg=theme.c("bg"),
            fg=theme.c("text_3"),
            font=theme.font("tiny"),
            anchor="e",
        )
        meta_label.pack(side="right")

        snippet_label = tk.Label(
            content,
            text="",
            bg=theme.c("bg"),
            fg=theme.c("text_2"),
            font=theme.font("small"),
            anchor="w",
        )
        snippet_label.pack(fill="x", padx=(theme.px(14), 0), pady=(theme.px(3), 0))

        parts: dict[str, Any] = {
            "frame": frame,
            "bar": bar,
            "content": content,
            "name_row": name_row,
            "name": name_label,
            "snippet": snippet_label,
            "meta_label": meta_label,
            "dot": dot,
            "oval": oval,
            "hover": False,
            "task_id": None,
        }
        # 绑定只做一次，回调里现取 parts["task_id"]：这一格换给另一条任务时
        # 不用重新绑定，也就不会有"绑一半"的中间状态。
        for widget in (frame, content, name_row, name_label, snippet_label, meta_label):
            widget.bind("<Button-1>", lambda _event, p=parts: self._activate_row(p))
            widget.bind("<Button-3>", lambda event, p=parts: self._open_row_menu_for(event, p))
            widget.bind("<Enter>", lambda _event, p=parts: self._hover_parts(p, True))
            widget.bind("<Leave>", lambda _event, p=parts: self._hover_parts(p, False))
        return parts

    def _update_task_row(self, parts: dict[str, Any], task: dict[str, Any]) -> None:
        theme = self.theme
        parts["task_id"] = str(task.get("id"))
        # 这一格可能是从上一条任务手上接过来的，悬停状态必须归零，
        # 否则鼠标早就不在上面了，行还亮着。
        parts["hover"] = False
        state = task_state(task)
        parts["name"].configure(
            text=str(task.get("name") or "未命名任务"),
            font=theme.font("strong"),
        )
        parts["meta_label"].configure(text=self._row_meta(task))
        parts["snippet"].configure(text=content_snippet(task, 40))
        try:
            parts["dot"].itemconfigure(
                parts["oval"], fill=theme.tone(store_module.STATE_TONE[state])
            )
        except tk.TclError:
            pass
        self._paint_parts(parts)

    def _activate_row(self, parts: dict[str, Any]) -> None:
        task_id = parts.get("task_id")
        if task_id:
            self.select_task(task_id)

    def _open_row_menu_for(self, event, parts: dict[str, Any]) -> None:
        task_id = parts.get("task_id")
        if task_id:
            self._open_row_menu(event, task_id)

    def _hover_parts(self, parts: dict[str, Any], hover: bool) -> None:
        parts["hover"] = hover
        self._paint_parts(parts)

    def _hover_row(self, task_id: str, hover: bool) -> None:
        parts = self._row_widgets.get(task_id)
        if not parts:
            return
        parts["hover"] = hover
        self._paint_parts(parts)

    def _paint_row(self, task_id: str) -> None:
        parts = self._row_widgets.get(task_id)
        if not parts:
            return
        self._paint_parts(parts)

    def _paint_parts(self, parts: dict[str, Any]) -> None:
        theme = self.theme
        selected = parts.get("task_id") is not None and parts["task_id"] == self.selected_id
        if selected:
            background = theme.c("accent_soft")
        elif parts["hover"]:
            background = theme.c("surface_3")
        else:
            background = theme.c("bg")
        try:
            parts["frame"].configure(bg=background)
            parts["content"].configure(bg=background)
            parts["name_row"].configure(bg=background)
            parts["name"].configure(
                bg=background,
                fg=theme.c("accent_label") if selected else theme.c("text"),
            )
            parts["snippet"].configure(bg=background)
            parts["meta_label"].configure(bg=background)
            parts["dot"].configure(bg=background)
            parts["bar"].configure(bg=theme.c("accent") if selected else background)
        except tk.TclError:
            return

    def _apply_selection(self) -> None:
        for task_id in self._row_widgets:
            self._paint_row(task_id)

    def _stash_editor(self) -> None:
        # 暂存不写入任务库，也不改变定时器。None 表示尚未保存的新任务。
        if self._is_dirty() or self._baseline is None:
            text = self.prompt_area.text
            self._task_drafts[self.selected_id] = (
                dict(self.draft), self._baseline, self.editor_scroll.canvas.yview()[0],
                text.index("insert"), text.yview()[0],
            )
        else:
            self._task_drafts.pop(self.selected_id, None)

    def _resume_editor(self) -> None:
        key = self.selected_id
        state = self._task_drafts.pop(key, None)
        if state is None:
            self.editor_scroll.scroll_to_top()
            return
        self.draft, self._baseline, position, cursor, text_position = state
        self._sync_editor_from_draft()
        self.prompt_area.text.mark_set("insert", cursor)
        self.editor_state.configure(text="已恢复未保存的草稿", fg=self.theme.c("warning"))
        self._set_status("草稿仅在本次运行中保留，保存后才会更新计划")

        def restore():
            if self.selected_id == key:
                self.editor_scroll.canvas.yview_moveto(position)
                self.prompt_area.text.yview_moveto(text_position)
        self.root.after_idle(restore)

    def select_task(self, task_id: str) -> None:
        if task_id == self.selected_id:
            return
        task = self.store.get(task_id)
        if not task:
            return
        self._stash_editor()
        self.selected_id = task_id
        # 选中的任务落在收起的分组里时先展开，否则列表上看不出它被选中了。
        group = store_module.state_group(task)
        if not self._group_open_state(group):
            self._group_open[group] = True
            self.refresh_tasks(force=True)
        self._apply_selection()
        self._load_task(task)
        self._resume_editor()

    def _load_task(self, task: dict[str, Any]) -> None:
        # 没有计划时间的任务（已完成、失败、暂停）不能回填"现在"：那个时间点往往
        # 已经过去了，用户一保存就会被问"是否立即执行"。回填 5 分钟后更符合预期。
        planned = parse_datetime(task.get("next_run")) or (now_local() + _dt.timedelta(minutes=5))
        self.draft = {
            "id": str(task.get("id")),
            "kind": str(task.get("kind") or "prompt"),
            "name": str(task.get("name") or ""),
            "content": str(task.get("content") or ""),
            "conversation": str(task.get("conversation_title") or ""),
            "schedule": str(task.get("schedule") or "once"),
            "date": planned.strftime("%Y-%m-%d"),
            "time": planned.strftime("%H:%M"),
            "interval": str(int(task.get("interval_minutes", 60) or 60)),
            "action": str(task.get("action") or "click"),
            "enabled": bool(task.get("enabled", True)),
            "retry": str(int(task.get("retry_limit", 0) or 0)),
            "retry_delay": str(int(task.get("retry_delay", 30) or 30)),
        }
        self._sync_editor_from_draft()
        self._baseline = self._editor_signature()
        self.editor_title.configure(text="编辑任务")
        self.delete_button.set_enabled(True)
        # 底栏这一格永远只说一件事：这条任务上一次跑成什么样。失败也写在
        # 这里，只是换个颜色——单独弹一块红字会一直留在那儿，看起来像刚出错。
        summary, failed = self._run_summary(task)
        self.editor_state.configure(
            text=_clip(summary, 52),
            fg=self.theme.c("danger") if failed else self.theme.c("text_3"),
        )
        self._set_status(f"已载入：{self.draft['name'] or '未命名任务'}")

    @staticmethod
    def _run_summary(task: dict[str, Any]) -> tuple[str, bool]:
        """编辑区底部那一格：上次跑成什么样。返回 (文案, 是否失败)。

        失败和成功用同一个位置、同一个长度，只换颜色和句首两个字——底栏
        不该因为出错就换一副样子。
        """

        stamp = parse_datetime(task.get("last_run"))
        failed = bool(str(task.get("last_error") or ""))
        if stamp is None:
            return ("上次执行失败" if failed else "还没有执行过"), failed
        duration = int(task.get("last_duration_ms") or 0) / 1000.0
        text = (
            f"上次 {config.format_short_datetime(stamp)} · {duration:.1f}s"
            f" · 共 {int(task.get('run_count') or 0)} 次"
        )
        return (f"失败 · {text}" if failed else text), failed

    def _sync_editor_from_draft(self) -> None:
        self.name_var.set(self.draft["name"])
        self.kind_var.set(self.draft["kind"])
        self.conversation_var.set(self.draft["conversation"])
        self.schedule_var.set(self.draft["schedule"])
        self.date_var.set(self.draft["date"])
        self.time_var.set(self.draft["time"])
        self.interval_var.set(self.draft["interval"])
        self.action_var.set(self.draft["action"])
        self.retry_var.set(self.draft["retry"])
        self.retry_delay_var.set(self.draft["retry_delay"])
        self.enabled_var.set(bool(self.draft["enabled"]))
        if hasattr(self, "prompt_area"):
            self.prompt_area.set(self.draft["content"])
            self._on_schedule_change(self.draft["schedule"])
            self._on_kind_change(self.draft["kind"])

    def _sync_draft_from_editor(self) -> None:
        self.draft["name"] = self.name_var.get().strip()
        self.draft["kind"] = self.kind_var.get() or "prompt"
        self.draft["conversation"] = self.conversation_var.get().strip()
        self.draft["schedule"] = self.schedule_var.get()
        self.draft["date"] = self.date_var.get().strip()
        self.draft["time"] = self.time_var.get().strip()
        self.draft["interval"] = self.interval_var.get().strip()
        self.draft["action"] = self.action_var.get()
        self.draft["retry"] = self.retry_var.get().strip()
        self.draft["retry_delay"] = self.retry_delay_var.get().strip()
        self.draft["enabled"] = bool(self.enabled_var.get())
        if hasattr(self, "prompt_area"):
            self.draft["content"] = self.prompt_area.get()

    def _editor_signature(self) -> tuple:
        return (
            self.draft["kind"],
            self.draft["name"],
            self.draft["content"],
            self.draft["conversation"],
            self.draft["schedule"],
            self.draft["date"],
            self.draft["time"],
            self.draft["interval"],
            self.draft["action"],
            self.draft["retry"],
            self.draft["retry_delay"],
            bool(self.draft["enabled"]),
        )

    def _is_dirty(self) -> bool:
        self._sync_draft_from_editor()
        return self._baseline is not None and self._editor_signature() != self._baseline

    def _confirm_discard(self) -> bool:
        if not self._is_dirty():
            return True
        return messagebox.askyesno(
            "放弃修改",
            "当前编辑的内容还没有保存，切换后会丢失。继续吗？",
            parent=self.root,
        )

    # ------------------------------------------------------------------
    # 任务操作
    # ------------------------------------------------------------------

    def new_task(self) -> None:
        if self.selected_id is not None:
            self._stash_editor()
        elif not self._confirm_discard():
            return
        self.selected_id = None
        self.draft = _empty_draft()
        self._sync_editor_from_draft()
        self._baseline = self._editor_signature()
        self.editor_title.configure(text="新建任务")
        self.delete_button.set_enabled(False)
        self.editor_state.configure(text="", fg=self.theme.c("text_3"))
        self._apply_selection()
        self._set_status("新建任务")
        self._resume_editor()

    def _retry_limit(self) -> int:
        try:
            value = int(float(self.draft["retry"] or "0"))
        except (TypeError, ValueError):
            return 0
        return max(0, min(5, value))

    def _retry_delay(self) -> int:
        try:
            value = int(float(self.draft["retry_delay"] or "30"))
        except (TypeError, ValueError):
            return 30
        return max(5, min(600, value))

    def _build_task_payload(self) -> Optional[dict[str, Any]]:
        self._sync_draft_from_editor()
        kind = self.draft["kind"]
        if kind == "prompt" and not self.draft["content"].strip():
            messagebox.showwarning("无法保存", "提示词内容不能为空。", parent=self.root)
            return None
        name = self.draft["name"] or KIND_LABELS.get(kind, "未命名任务")

        schedule = self.draft["schedule"]
        current = now_local()
        try:
            if schedule == "interval":
                minutes = int(float(self.draft["interval"] or "60"))
                if minutes < 1 or minutes > 525600:
                    raise ValueError
                next_run = current + _dt.timedelta(minutes=minutes)
                interval = minutes
            else:
                next_run = _dt.datetime.strptime(f"{self.draft['date']} {self.draft['time']}", "%Y-%m-%d %H:%M")
                interval = 60
                if schedule == "daily" and next_run <= current:
                    next_run += _dt.timedelta(days=1)
                if schedule == "once" and next_run < current - _dt.timedelta(minutes=1):
                    if not messagebox.askyesno(
                        "时间已经过去",
                        "该时间已经过去，保存后会立即执行。继续吗？",
                        parent=self.root,
                    ):
                        return None
        except (TypeError, ValueError):
            messagebox.showwarning(
                "时间格式错误",
                "日期请使用 2026-11-06，时间请使用 22:30，间隔请填正整数分钟。",
                parent=self.root,
            )
            return None

        return {
            "kind": kind,
            "name": name[:80],
            "content": self.draft["content"],
            "conversation_title": self.draft["conversation"][:200],
            "schedule": schedule,
            "next_run": iso_datetime(next_run),
            "interval_minutes": interval,
            "action": self.draft["action"],
            "retry_limit": self._retry_limit(),
            "retry_delay": self._retry_delay(),
            "enabled": bool(self.draft["enabled"]),
            "status": "waiting" if self.draft["enabled"] else "paused",
            "last_error": "",
        }

    def save_task(self) -> Optional[str]:
        payload = self._build_task_payload()
        if payload is None:
            return None
        try:
            if self.draft["id"]:
                self.store.replace(str(self.draft["id"]), payload)
                task_id = str(self.draft["id"])
                message = "已更新"
            else:
                created = self.store.add(payload)
                task_id = str(created["id"])
                self.draft["id"] = task_id
                message = "已保存"
            self._task_drafts.pop(self.selected_id, None)
            self.selected_id = task_id
            self.editor_state.configure(text="已保存", fg=self.theme.c("success"))
            self._baseline = self._editor_signature()
            self._list_signature = None
            self.refresh_tasks(force=True)
            if self.scheduler:
                self.scheduler.wake()
            self.editor_title.configure(text="编辑任务")
            self.delete_button.set_enabled(True)
            self._set_status(f"{message}：{payload['name']}")
            self.log("success", f"{message}：{payload['name']}")
            return task_id
        except Exception as exc:
            self.log("error", f"保存失败：{friendly_error(exc)}")
            messagebox.showerror("保存失败", friendly_error(exc), parent=self.root)
            return None

    def save_and_run(self) -> None:
        task_id = self.save_task()
        if task_id:
            self.run_task(task_id)

    def delete_task(self, task_id: Optional[str] = None) -> None:
        target = str(task_id or self.draft["id"] or "")
        if not target:
            self._set_status("当前编辑区是新建任务，没有可删除的记录。")
            return
        task = self.store.get(target)
        if not task:
            return
        if not messagebox.askyesno(
            "删除任务",
            f"确定删除“{task.get('name')}”吗？删除后无法恢复。",
            parent=self.root,
        ):
            return
        self.store.delete(target)
        self._task_drafts.pop(target, None)
        self.log("info", f"已删除：{task.get('name')}")
        self._list_signature = None
        if self.draft["id"] != target:
            self.refresh_tasks(force=True)
            self._set_status("已删除")
            return
        self.selected_id = None
        self.draft = _empty_draft()
        self._sync_editor_from_draft()
        self._baseline = self._editor_signature()
        self.editor_title.configure(text="新建任务")
        self.delete_button.set_enabled(False)
        self.editor_state.configure(text="", fg=self.theme.c("text_3"))
        self.refresh_tasks(force=True)
        self._set_status("已删除")
        self._resume_editor()

    def duplicate_task(self, task_id: str) -> None:
        task = self.store.get(task_id)
        if not task:
            return
        copy = {
            key: value
            for key, value in task.items()
            if key not in ("id", "created_at", "updated_at", "last_run", "last_error", "run_count", "last_duration_ms")
        }
        copy["name"] = f"{task.get('name') or '未命名任务'} 副本"[:80]
        copy["enabled"] = False
        copy["status"] = "paused"
        # 副本默认暂停，但下次执行时间不能留在过去，否则一启用就会被判为过期。
        now = now_local()
        upcoming = parse_datetime(copy.get("next_run"))
        if upcoming is None or upcoming <= now:
            future = advance_next_run_past_now(copy, now) if copy.get("schedule") != "once" else None
            copy["next_run"] = iso_datetime(future or now + _dt.timedelta(minutes=5))
        created = self.store.add(copy)
        self._list_signature = None
        self.refresh_tasks(force=True)
        self.log("info", f"已复制：{created.get('name')}")
        self._set_status(f"已复制：{created.get('name')}")

    def tidy_tasks(self) -> None:
        tasks = self.store.tasks()
        if len(tasks) < 2:
            messagebox.showinfo("整理任务", "任务太少，暂时不需要整理。", parent=self.root)
            return
        TidyDialog(self.root, self.theme, tasks, self._apply_tidy)

    def _apply_tidy(self, task_ids: list[str]) -> None:
        removed = self.store.delete_many(task_ids)
        for key in task_ids:
            self._task_drafts.pop(key, None)
        if self.draft["id"] and self.draft["id"] in set(task_ids):
            self.selected_id = None
            self.draft = _empty_draft()
            self._sync_editor_from_draft()
            self._baseline = self._editor_signature()
            self.editor_title.configure(text="新建任务")
            self.delete_button.set_enabled(False)
            self.editor_state.configure(text="", fg=self.theme.c("text_3"))
            self._resume_editor()
        if self.selected_id and not self.store.get(self.selected_id):
            self.selected_id = None
        self._list_signature = None
        self.refresh_tasks(force=True)
        self.log("info", f"整理完成：删除 {removed} 个任务")
        self._set_status(f"已删除 {removed} 个任务，剩余 {len(self.store.tasks())} 个")

    def _open_row_menu(self, event, task_id: str) -> None:
        task = self.store.get(task_id)
        if not task:
            return
        theme = self.theme
        enabled = bool(task.get("enabled"))
        menu = tk.Menu(
            self.root,
            tearoff=0,
            bg=theme.c("surface"),
            fg=theme.c("text"),
            activebackground=theme.c("accent"),
            activeforeground=theme.c("accent_text"),
            bd=0,
            relief="flat",
            font=theme.font("body"),
        )
        menu.add_command(label="暂停" if enabled else "启用", command=lambda: self.toggle_task(task_id))
        menu.add_command(label="运行已保存版本", command=lambda: self.run_task(task_id))
        if task_id in self._task_drafts or (self.selected_id == task_id and self._is_dirty()):
            menu.add_command(label="放弃未保存的修改", command=lambda: self._discard_task_draft(task_id))
        menu.add_separator()
        menu.add_command(label="复制一份", command=lambda: self.duplicate_task(task_id))
        menu.add_command(label="删除", command=lambda: self.delete_task(task_id))
        try:
            menu.tk_popup(int(event.x_root), int(event.y_root))
        except tk.TclError:
            pass
        finally:
            try:
                menu.grab_release()
            except tk.TclError:
                pass

    def _discard_task_draft(self, task_id: str) -> None:
        task = self.store.get(task_id)
        if task and messagebox.askyesno("放弃草稿", "恢复这条任务上次保存的版本？", parent=self.root):
            self._task_drafts.pop(task_id, None)
            if task_id == self.selected_id:
                self._load_task(task)
            self._set_status("已放弃这条任务的未保存修改")

    def toggle_task(self, task_id: str) -> None:
        task = self.store.get(task_id)
        if not task:
            return
        enabled = not bool(task.get("enabled"))
        self.store.update_task(
            task_id,
            enabled=enabled,
            status="waiting" if enabled else "paused",
            last_error="",
        )
        if self.selected_id == task_id:
            self.enabled_var.set(enabled)
            self.draft["enabled"] = enabled
            if self._baseline:
                self._baseline = (*self._baseline[:-1], enabled)
        if task_id in self._task_drafts:
            draft, baseline, *position = self._task_drafts[task_id]
            draft["enabled"] = enabled
            if baseline:
                baseline = (*baseline[:-1], enabled)
            self._task_drafts[task_id] = (draft, baseline, *position)
        self._list_signature = None
        self.refresh_tasks(force=True)
        if self.scheduler:
            self.scheduler.wake()
        self.log("info", f"{'启用' if enabled else '暂停'}：{task.get('name')}")

    def run_task(self, task_id: Optional[str] = None) -> None:
        task_id = task_id or self.selected_id
        if not task_id:
            messagebox.showinfo("立即运行", "请先在左侧选择一个任务。", parent=self.root)
            return
        if (
            not is_lifecycle(self.store.get(task_id) or {})
            and not self.store.setting("recognition_enabled", True)
            and not self.store.setting("anchor_composer")
            and not self.store.setting("composer_rect")
        ):
            messagebox.showwarning(
                "尚未校准",
                "实时识别已关闭，且没有保存过输入框位置。请先在设置页完成一次识别。",
                parent=self.root,
            )
            return
        if not self.scheduler:
            return
        if not self.scheduler.trigger(str(task_id), "manual"):
            self._set_status("该任务正在执行中。")

    # ------------------------------------------------------------------
    # 设置操作
    # ------------------------------------------------------------------

    def _save_keywords(self) -> None:
        self.store.update_settings(target_keywords=self.keywords_var.get().strip())

    def _save_auto_launch(self) -> None:
        self.store.update_settings(auto_launch_target=bool(self.auto_launch_var.get()))
        self._set_status("执行前自动拉起：" + ("开" if self.auto_launch_var.get() else "关"))

    def _save_v2ray_path(self) -> None:
        path = apps_module.tidy_path(self.v2ray_path_var.get())
        self.v2ray_path_var.set(path)
        self.store.update_settings(v2ray_path=path)
        self._refresh_apps()

    def _save_autostart(self) -> None:
        enabled = bool(self.autostart_var.get())
        ok, reason = apps_module.set_autostart(enabled)
        if not ok:
            self.autostart_var.set(apps_module.autostart_enabled())
            messagebox.showwarning(
                "开机自启", f"设置失败：{reason}", parent=self.root
            )
            return
        self._set_status("已设为开机自动启动" if enabled else "已取消开机自动启动")

    def _apply_hotkey(self, enabled: bool) -> tuple[bool, str]:
        """按设置注册或注销全局热键。返回 (成功, 原因)。"""

        if enabled:
            if self._hotkey is not None and self._hotkey.active:
                return True, ""
            if self._hotkey is None:
                self._hotkey = GlobalHotkey(lambda: self.emit("hotkey", None))
            ok, reason = self._hotkey.start()
            if not ok:
                # 注册失败时线程已经退出了，留着这个对象只会让人以为它还活着。
                self._hotkey = None
                return False, reason
            return True, ""
        if self._hotkey is not None:
            self._hotkey.stop()
            self._hotkey = None
        return True, ""

    def _start_hotkey(self) -> None:
        """启动时按保存的设置注册热键。

        注册失败要把开关纠正成关：显示"已启用"、按下去却没反应，是比直接
        报错更难查的状态。
        """

        wanted = bool(self.store.setting("global_hotkey", True))
        ok, reason = self._apply_hotkey(wanted)
        if wanted and not ok:
            self.hotkey_var.set(False)
            self.store.update_settings(global_hotkey=False)
            self.log("warning", f"全局热键没有启用：{reason}")

    def _save_hotkey(self) -> None:
        enabled = bool(self.hotkey_var.get())
        ok, reason = self._apply_hotkey(enabled)
        if not ok:
            self.hotkey_var.set(False)
            self.store.update_settings(global_hotkey=False)
            messagebox.showwarning("全局热键", f"启用失败：{reason}", parent=self.root)
            return
        self.store.update_settings(global_hotkey=enabled)
        self._set_status(f"全局热键已启用：{HOTKEY_LABEL}" if enabled else "全局热键已关闭")

    def _save_tray(self) -> None:
        enabled = bool(self.tray_var.get())
        if not enabled:
            if self._in_tray:
                # 图标撤掉之后窗口就再也叫不回来了，先把窗口放出来。
                self._restore_from_tray()
            self._stop_tray()
            self.store.update_settings(tray_enabled=False)
            self._set_status("托盘图标已关闭")
            return
        self.store.update_settings(tray_enabled=True)
        self._start_tray()
        if self._tray is None:
            self.tray_var.set(False)
            self.store.update_settings(tray_enabled=False)
            messagebox.showwarning(
                "托盘",
                "托盘图标没有起来，可能是通知区域没有运行。\n"
                "关掉这个开关后，关闭窗口会按「关闭窗口时」的设置处理。",
                parent=self.root,
            )
            return
        self._set_status("托盘图标已启用")

    def _save_close_action(self) -> None:
        action = normalize_close_action(self.close_action_var.get())
        self.close_action_var.set(action)
        self.store.update_settings(close_action=action)
        self._set_status(f"关闭窗口时：{CLOSE_ACTION_LABELS.get(action, action)}")

    def _save_minimize_tray(self) -> None:
        enabled = bool(self.minimize_tray_var.get())
        self.store.update_settings(minimize_to_tray=enabled)
        if not enabled and self._in_tray:
            self._restore_from_tray()
        self._set_status("最小化时收进托盘" if enabled else "最小化时留在任务栏")

    def _save_start_hidden(self) -> None:
        enabled = bool(self.start_hidden_var.get())
        self.store.update_settings(start_hidden=enabled)
        self._set_status("开机启动时不显示窗口" if enabled else "开机启动时显示窗口")

    def _save_launch_v2ray(self) -> None:
        self.store.update_settings(launch_v2ray_first=bool(self.launch_v2ray_var.get()))

    def _open_v2ray_folder(self) -> None:
        path = apps_module.tidy_path(self.v2ray_path_var.get())
        if not path:
            path = apps_module.detect_v2ray_path()
        if not path:
            self._set_status("还没有绑定 v2rayN，先点「自动检测」")
            return
        folder = os.path.dirname(path)
        try:
            os.startfile(folder)  # type: ignore[attr-defined]
        except Exception as exc:
            self._set_status(f"无法打开：{friendly_error(exc)}")

    def _save_recognition(self) -> None:
        self.store.update_settings(
            recognition_enabled=bool(self.recognition_var.get()),
            verify_paste=bool(self.verify_paste_var.get()),
            verify_send=bool(self.verify_send_var.get()),
            strict_conversation=bool(self.strict_var.get()),
            show_overlay=bool(self.overlay_var.get()),
        )
        self._set_status("识别设置已保存")

    # -- 目标窗口 ------------------------------------------------------

    @staticmethod
    def _lock_window_text(settings: dict) -> str:
        hwnd = int(settings.get("target_window_hwnd") or 0)
        title = str(settings.get("target_window_title") or "").strip()
        if hwnd:
            info = winapi.window_by_hwnd(hwnd)
            name = str((info or {}).get("title") or title or "").strip()
            if info is None:
                return f"锁定的窗口已经不在了（句柄 {hwnd}），改回按关键词找"
            return f"已锁定：{name or '未命名窗口'}"
        if title:
            return f"按标题锁定：{title}"
        return "自动选择主窗口，优先匹配目标应用进程"

    def _lock_target_window(self) -> None:
        settings = self._target_settings()
        settings.update(target_window_hwnd=0, target_window_title="", target_window_process="")
        info = apps_module.locate_target(settings, self.root_hwnd)
        if not info:
            self._set_status("没有可锁定的目标主窗口，请先启动或恢复应用。")
            return
        title = str(info.get("title") or "")
        self.store.update_settings(target_window_hwnd=info["hwnd"], target_window_title=title,
                                   target_window_process=info["process_name"])
        self.lock_window_var.set(self._lock_window_text(self.store.settings()))
        self._set_status(f"已锁定目标：{title or info['process_name']} · HWND={info['hwnd']}")

    def _clear_target_window(self) -> None:
        self.store.update_settings(target_window_hwnd=0, target_window_title="", target_window_process="")
        self.lock_window_var.set(self._lock_window_text(self.store.settings()))
        self._set_status("已取消窗口锁定")

    def _save_window_policy(self) -> None:
        size = str(self.window_size_var.get() or "").strip()
        self.store.update_settings(
            force_window_size=bool(self.force_size_var.get()),
            target_window_size=size,
        )
        if not bool(self.force_size_var.get()):
            self._set_status("执行前不改窗口大小")
            return
        parsed = winapi.parse_window_size(size)
        if size and parsed is None:
            self._set_status("尺寸格式不认识，用 1600x1000 或 max")
            return
        self._set_status(f"执行前把目标窗口调成 {f'{parsed[0]}x{parsed[1]}' if parsed else '最大化'}")


    def _save_delay(self) -> None:
        try:
            value = float(self.delay_var.get())
        except (TypeError, ValueError):
            value = 1.2
        value = max(0.3, min(10.0, value))
        self.store.update_settings(step_delay_seconds=value)
        self._set_status(f"步骤间隔：{value:g} 秒")

    def _save_execution(self) -> None:
        try:
            minutes = max(0, min(60, int(float(self.catch_up_var.get()))))
        except (TypeError, ValueError):
            minutes = 5
        self.store.update_settings(
            catch_up_seconds=minutes * 60,
            restore_target_geometry=bool(self.restore_var.get()),
        )
        self._set_status("执行设置已保存")

    def _on_theme_change(self, value: str) -> None:
        if value == self.theme.mode:
            return
        self._sync_draft_from_editor()
        snippet = self.snippet_area.get()
        scroll = self.editor_scroll.canvas.yview()[0]
        self.store.update_settings(theme=value)
        self.theme = Theme(value, winapi.get_system_dpi())
        self.overlay.retheme(self.theme)
        self._build()
        self.refresh_tasks(force=True)
        self._sync_editor_from_draft()
        self.editor_title.configure(text="编辑任务" if self.selected_id else "新建任务")
        self.delete_button.set_enabled(bool(self.selected_id))
        self.snippet_title.configure(text="编辑片段" if self.selected_snippet_id else "新建片段")
        self.snippet_delete_button.set_enabled(bool(self.selected_snippet_id))
        self.snippet_area.set(snippet)
        self.refresh_snippets(force=True)
        self.root.after_idle(lambda: self.editor_scroll.canvas.yview_moveto(scroll))
        self._refresh_anchor_labels()
        self._set_status("主题已切换")

    def _toggle_topmost(self) -> None:
        enabled = bool(self.topmost_var.get())
        self.store.update_settings(always_on_top=enabled)
        self._apply_topmost()
        self._set_status("窗口置顶已开启" if enabled else "窗口置顶已关闭")

    def _restore_topmost_on_focus(self, event):
        if (event.widget is self.root and not self._opening_target
                and getattr(self, "_restore_pin", False)):
            self._restore_pin = False
            self._apply_topmost()

    def _apply_topmost(self) -> None:
        enabled = bool(self.topmost_var.get())
        try:
            self.root.attributes("-topmost", enabled)
            if self.root_hwnd:
                winapi.set_topmost(self.root_hwnd, enabled)
        except tk.TclError:
            pass

    def _open_data_dir(self) -> None:
        try:
            os.startfile(str(config.BASE_DIR))  # type: ignore[attr-defined]
        except Exception as exc:
            self._set_status(f"无法打开目录：{friendly_error(exc)}")

    def _target_settings(self):
        settings = self.store.settings()
        settings["target_keywords"] = self.keywords_var.get().strip()
        return settings

    def _refresh_target(self, manual=False):
        try:
            settings = self._target_settings()
            window = apps_module.locate_target(settings, self.root_hwnd, include_hidden=True)
            if window:
                name = window.get("title") or window["process_name"]
                status = apps_module.window_state(window)
                self.target_var.set(f"{self._short(name, 20)} · {status}")
                if manual:
                    self.store.update_settings(target_title=window["title"], target_process=window["process_name"])
                    self.log("info", f"已找到 {window['process_name']} · {status} · HWND={window['hwnd']}")
                return window
            running = apps_module.managed_target(settings) and apps_module.target_app(settings).running()
            state = "进程已运行，等待主窗口" if running else "未找到目标主窗口"
            self.target_var.set(state)
            if manual:
                self.log("warning", state)
        except Exception as exc:
            self.target_var.set("检测异常")
            if manual:
                self.log("error", f"检测失败：{friendly_error(exc)}")
        return None

    def detect_target(self) -> None:
        self._refresh_target(manual=True)

    @staticmethod
    def _short(text: str, limit: int = 28) -> str:
        text = text.strip()
        return text if len(text) <= limit else text[: limit - 1] + "…"

    def _capture_target(self, hwnd: int) -> Optional[locator.Frame]:
        """隐藏自身、激活目标窗口后截图，避免把自己截进去。"""

        try:
            self.root.withdraw()
            self.root.update_idletasks()
        except tk.TclError:
            pass
        try:
            if winapi.input_desktop_active() is False or not winapi.ensure_foreground(hwnd):
                self._set_status("无法确认目标窗口在前台，未采集画面。")
                return None
            # 恢复窗口和隐藏预览都会触发重绘。只在位置稳定、画面可见时取样。
            previous = None
            for delay in (.16, .22, .35, .50):
                time.sleep(delay)
                current = winapi.get_client_rect(hwnd)
                if (current and current == previous and winapi.foreground_window() == hwnd
                        and winapi.exposed_ratio(hwnd) >= .8):
                    frame = locator.grab(hwnd)
                    if frame and frame.rect == current:
                        return frame
                previous = current
            return None
        except Exception as exc:
            self._set_status(f"截图失败：{friendly_error(exc)}")
            return None
        finally:
            try:
                self.root.deiconify()
                self._apply_topmost()
                self.root.lift()
            except tk.TclError:
                pass

    def calibrate(self) -> None:
        settings = self._target_settings()
        window = self._refresh_target(manual=True)
        if window and window.get("visible", True) and not window.get("minimized"):
            self._preview_window(window, retry=True)
        else:
            self._recover_preview(settings)

    def _recover_preview(self, settings):
        if not settings.get("auto_launch_target", True):
            self._set_status("没有可用于预览的窗口，请先在应用页恢复窗口。")
            return
        if self._opening_target or self._hidden_for_action:
            self._set_status("正在恢复应用，请稍候。")
            return
        self._opening_target = True
        self._set_status("正在恢复目标主窗口，随后自动识别…")

        def recover():
            try:
                restored = apps_module.recover_target(settings, self.log_async)
                self.emit("calibration_ready", restored)
            except Exception as exc:
                self.emit("calibration_ready", friendly_error(exc))

        threading.Thread(target=recover, daemon=True).start()


    def _preview_window(self, window, retry=False) -> None:
        hwnd = int(window["hwnd"])
        frame = self._capture_target(hwnd)
        if frame is None:
            settings = self._target_settings()
            if retry and settings.get("auto_launch_target") and apps_module.managed_target(settings):
                self.log("warning", "首次截图未成功，重新查找主窗口后再试一次。")
                self._recover_preview(settings)
                return
            messagebox.showwarning("无法截图", "目标窗口未稳定显示、失去焦点或被遮挡。请检查窗口后重试。", parent=self.root)
            return

        dialog = CalibrationDialog(
            self.root,
            self.theme,
            self.store.settings(),
            window,
            frame,
            recapture=lambda: self._capture_target(hwnd),
            on_save=self._apply_calibration,
        )

        self.log("info", f"校准预览 {config.APP_VERSION} · {frame.width}×{frame.height} · "
                 f"输入框={dialog.source} · 按钮={dialog.kind} · 搜索={dialog.search_source if dialog.search else '未定位'}")

    def _apply_calibration(self, patch: dict[str, Any]) -> None:
        self.store.update_settings(**patch)
        self._calibrated_at = str(patch.get("calibrated_at") or "")
        self._refresh_anchor_labels()
        self._list_signature = None
        self.log("success", "识别结果已保存。")
        self._set_status("识别结果已保存")

    def manual_anchor(self, kind: str) -> None:
        labels = {"composer": "输入框", "send": "发送按钮", "search": "对话搜索"}
        name = labels.get(kind, "位置")
        if not messagebox.askokcancel(
            f"手动指定{name}",
            f"点击“确定”后窗口会隐藏。\n\n把鼠标移到{name}上，不要点击，然后在 15 秒内按一次 F8。",
            parent=self.root,
        ):
            return

        capture = VirtualCapture(15.0)
        point: Optional[tuple[int, int]] = None
        try:
            self.root.withdraw()
            self.root.update_idletasks()
            capture.start()
            point = capture.wait()
        finally:
            capture.stop()
            try:
                self.root.deiconify()
                self._apply_topmost()
                self.root.lift()
            except tk.TclError:
                pass

        if point is None:
            messagebox.showwarning("捕获失败", capture.error or "没有收到 F8。", parent=self.root)
            return
        try:
            hwnd = winapi.point_to_root_window(*point)
            rect = winapi.get_client_rect(hwnd) if hwnd else None
            if not rect:
                raise AutomationError("无法读取该位置所在窗口。")
            anchor = {
                "rx": round((point[0] - rect["left"]) / max(1, rect["width"]), 6),
                "ry": round((point[1] - rect["top"]) / max(1, rect["height"]), 6),
                "space": "client",
            }
            self.store.update_settings(**{f"anchor_{kind}": anchor})
            self._refresh_anchor_labels()
            self._set_status(f"{name}已保存")
        except Exception as exc:
            messagebox.showwarning("捕获失败", friendly_error(exc), parent=self.root)

    def _refresh_anchor_labels(self) -> None:
        settings = self.store.settings()
        for key, variable in self.anchor_vars.items():
            anchor = settings.get(f"anchor_{key}")
            if isinstance(anchor, dict):
                try:
                    variable.set(f"已保存 · {float(anchor.get('rx', 0)):.3f}, {float(anchor.get('ry', 0)):.3f}")
                except (TypeError, ValueError):
                    variable.set("已保存")
            else:
                variable.set("未设置")
        self._refresh_target()
        stamp = str(settings.get("calibrated_at") or "")
        self.calibrated_var.set(f"上次保存校准：{config.format_datetime(stamp)}" if stamp else "尚未保存自动校准结果")

    # ------------------------------------------------------------------
    # 调度与事件
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 快捷键与命令面板
    # ------------------------------------------------------------------

    def _bind_shortcuts(self) -> None:
        """全局快捷键。全部绑在 root 上，切到哪个视图都能用。"""

        # Ctrl+S / Ctrl+N / Ctrl+Enter 按当前视图分派：在片段页里按 Ctrl+S
        # 存的应该是片段，而不是背后那个看不见的任务编辑器。
        bindings = (
            ("<Control-k>", self.open_palette),
            ("<Control-K>", self.open_palette),
            ("<Control-n>", self._shortcut_new),
            ("<Control-s>", self._shortcut_save),
            ("<Control-Return>", self._shortcut_run),
        )
        for sequence, handler in bindings:
            try:
                self.root.bind_all(sequence, lambda _event, h=handler: h())
            except tk.TclError:
                pass

    def _shortcut_new(self) -> None:
        if self.view == "snippets":
            self.new_snippet()
        elif self.view == "tasks":
            self.new_task()

    def _shortcut_save(self) -> None:
        if self.view == "snippets":
            self.save_snippet()
        elif self.view == "tasks":
            self.save_task()

    def _shortcut_run(self) -> None:
        if self.view == "snippets":
            self.send_snippet()
        elif self.view == "tasks":
            self.save_and_run()

    def open_palette(self) -> None:
        if self._palette is not None:
            # 再按一次 Ctrl+K 就是收起，符合"同一个键开同一个面板"的直觉。
            try:
                self._palette.close()
            except Exception:
                pass
            self._palette = None
            return
        try:
            self._palette = CommandPalette(
                self.root,
                self.theme,
                self._palette_commands(),
                on_close=self._on_palette_closed,
            )
        except tk.TclError:
            self._palette = None

    def _on_palette_closed(self) -> None:
        self._palette = None

    def _summon(self) -> None:
        """全局热键按下了：把窗口叫到前台，顺手打开命令面板。

        动作执行期间窗口是自己藏起来的，这时不能再拉出来——它会正好盖住
        目标窗口上要点的位置。宁可不响应，也不要在自动化中途插一杠。
        """

        if self._hidden_for_action or (self.scheduler is not None and self.scheduler.is_busy()):
            self.log("warning", "正在执行动作，热键暂时不唤出窗口。")
            return
        if self._in_tray:
            self._restore_from_tray()
        try:
            if str(self.root.state()) == "withdrawn":
                self.root.deiconify()
            self.root.lift()
            self._apply_topmost()
        except tk.TclError:
            return
        hwnd = self.root_hwnd
        if not hwnd:
            try:
                hwnd = winapi.root_window(int(self.root.winfo_id()))
            except Exception:
                hwnd = 0
        if hwnd:
            # 光 lift 不够：Windows 会把前台切换权交给"用户刚点过的那个程序"，
            # 从别的进程调过来的窗口只能靠 SetForegroundWindow 争取一下。
            winapi.activate_window(hwnd)
        if self._palette is None:
            self.open_palette()

    def _palette_commands(self) -> list[Command]:
        """面板里的每一条命令。顺序就是默认顺序：先视图，再动作，最后数据。"""

        items: list[Command] = []

        def add(
            label: str,
            run: Callable[[], Any],
            group: str = "",
            hint: str = "",
            keywords: str = "",
        ) -> None:
            items.append(Command(label=label, group=group, hint=hint, keywords=keywords, run=run))

        for key, text in (
            ("tasks", "任务"),
            ("snippets", "片段"),
            ("chats", "对话"),
            ("apps", "应用"),
            ("log", "日志"),
            ("settings", "设置"),
        ):
            add(f"打开：{text}", lambda k=key: self.show_view(k), "视图", "视图", text)

        add("新建任务", self.new_task, "任务", "Ctrl+N", "new task 新建")
        add("新建片段", lambda: (self.show_view("snippets"), self.new_snippet()), "片段", "", "new snippet")
        add("扫描对话", lambda: (self.show_view("chats"), self.scan_conversations()), "对话", "", "scan 刷新")
        add("新建对话", lambda: (self.show_view("chats"), self.new_conversation()), "对话", "", "new chat")
        add("停止生成", self.stop_generation, "动作", "", "stop 暂停")
        add("清空输入框", self.clear_input, "动作", "", "clear 清空")
        add("启动 Codex", self._app_launch_codex, "应用", "", "start launch 打开")
        add("关闭 Codex", self._app_close_codex, "应用", "", "quit close 退出")
        add("启动 v2rayN", self._app_launch_v2ray, "应用", "", "proxy 代理")
        add("一键启动 v2rayN → Codex", self._app_start_chain, "应用", "", "chain 启动")
        add(
            "排查窗口抢点击",
            lambda: (self.show_view("apps"), self._scan_topmost(repair=False)),
            "应用",
            "",
            "topmost 置顶 点不动 抢鼠标 卡住 click",
        )
        add("打开数据目录", self._open_data_dir, "设置", "", "data folder")
        if self._tray is not None:
            add("收进托盘", lambda: self._hide_to_tray(), "窗口", "", "tray hide 隐藏")
        add(
            "恢复定时任务" if self.scheduler is not None and self.scheduler.is_paused() else "暂停定时任务",
            self._toggle_pause,
            "窗口",
            "",
            "pause resume 暂停 恢复",
        )
        add("退出 CueRelay", self._quit, "窗口", "", "quit exit 关闭")

        for task in self.store.tasks():
            name = str(task.get("name") or "未命名任务")
            task_id = str(task.get("id"))
            add(
                f"执行：{name}",
                lambda i=task_id: self.run_task(i),
                "任务",
                kind_label(task),
                f"{name} run",
            )
            add(
                f"编辑：{name}",
                lambda i=task_id: self._open_task_from_palette(i),
                "任务",
                "打开",
                f"{name} open edit",
            )

        for snippet in self.store.snippets():
            name = str(snippet.get("name") or "片段")
            snippet_id = str(snippet.get("id"))
            add(
                f"发送片段：{name}",
                lambda i=snippet_id: self._send_snippet_by_id(i),
                "片段",
                "立即发送",
                f"{name} send",
            )
            add(
                f"编辑片段：{name}",
                lambda i=snippet_id: (self.show_view("snippets"), self.select_snippet(i)),
                "片段",
                "打开",
                f"{name} edit",
            )

        # 命令面板里只放"人开的对话"，而且只放最近的一批。
        # 900 多条全塞进去，面板一打开就是一整屏同名条目，搜索反而更难用。
        recent = [
            item
            for item in self._conversations
            if not item.archived and not item.is_subagent
        ][:80]
        for item in recent:
            title = item.title
            add(
                f"切换对话：{title}",
                lambda t=title: self.open_conversation(t),
                "对话",
                item.project or "无项目",
                f"{title} {item.project} {item.cwd}",
            )

        return items

    def _open_task_from_palette(self, task_id: str) -> None:
        self.show_view("tasks")
        self.select_task(task_id)

    def _send_snippet_by_id(self, snippet_id: str) -> None:
        item = self.store.get_snippet(snippet_id)
        if item is None:
            return
        content = str(item.get("content") or "")
        name = str(item.get("name") or "片段")
        self._run_toolbox(f"发送「{name}」", lambda toolbox: toolbox.send(content, name=name))
        self.store.touch_snippet(snippet_id)
        self.refresh_snippets(force=True)

    def _start_scheduler(self) -> None:
        self.scheduler = Scheduler(self.store, self.emit, exclude_hwnd=self.root_hwnd)
        self.scheduler.start()
        self.engine_var.set("调度运行中")
        self._refresh_anchor_labels()

    def emit(self, event: str, payload: Any) -> None:
        self.events.put((event, payload))

    def _capture_root_hwnd(self) -> None:
        try:
            self.root_hwnd = winapi.root_window(int(self.root.winfo_id()))
            if self.scheduler:
                self.scheduler.exclude_hwnd = self.root_hwnd
            self._apply_topmost()
            self._apply_frame_theme()
        except tk.TclError:
            pass

    def _drain_events(self) -> None:
        try:
            while True:
                event, payload = self.events.get_nowait()
                if event == "log":
                    level, message = payload
                    self.log(level, message)
                elif event == "refresh":
                    self.refresh_tasks()
                    self._update_tray_tip()
                    self._check_tray_failure()
                elif event == "prepare":
                    # 从这里开始窗口是藏起来的，热键不能把它拉出来。
                    self._hidden_for_action = True
                    try:
                        self._before_action_state = self.root.state()
                        self.root.withdraw()
                    except tk.TclError:
                        continue
                    if hasattr(payload, "set"):
                        payload.set()
                elif event == "restore":
                    self._hidden_for_action = False
                    # 用户自己把窗口收进托盘了，任务跑完不能顺手弹回来——
                    # 那看起来像程序自己跳出来了。
                    if self._in_tray or self._before_action_state == "withdrawn":
                        pass
                    else:
                        try:
                            self.root.state(self._before_action_state)
                            self._apply_topmost()
                        except tk.TclError:
                            pass
                elif event == "hotkey":
                    try:
                        self._summon()
                    except tk.TclError:
                        pass
                elif event == "tray_show":
                    try:
                        # 动作执行中窗口是故意藏起来的，这时从托盘叫出来会正好
                        # 盖住目标窗口上要点的位置。
                        if self._hidden_for_action:
                            self.log("warning", "正在执行动作，先不唤出窗口。")
                        else:
                            self._restore_from_tray()
                    except tk.TclError:
                        pass
                elif event == "tray_palette":
                    try:
                        if self._hidden_for_action:
                            self.log("warning", "正在执行动作，先不唤出窗口。")
                        else:
                            self._restore_from_tray()
                            if self._palette is None:
                                self.open_palette()
                    except tk.TclError:
                        pass
                elif event == "tray_start_codex":
                    self._app_launch_codex()
                elif event == "tray_stop_codex":
                    self._app_close_codex()
                elif event == "tray_run_next":
                    self._tray_run_next()
                elif event == "tray_pause":
                    self._toggle_pause()
                elif event == "tray_topmost":
                    try:
                        self._restore_from_tray()
                        self.show_view("apps")
                        self._scan_topmost(repair=True)
                    except tk.TclError:
                        pass
                elif event == "tray_quit":
                    self._quit()
                elif event == "overlay":
                    try:
                        apply_event(self.overlay, payload)
                    except tk.TclError:
                        pass
                elif event == "calibration_ready":
                    self._opening_target = False
                    if isinstance(payload, dict):
                        self._preview_window(payload)
                    else:
                        self.log("error", f"校准未完成：{payload}")
                elif event == "apps":
                    if payload in ("foreground", "foreground_failed"):
                        self._opening_target = False
                        if payload == "foreground_failed" and self.root.winfo_viewable():
                            self._restore_pin = False
                            self._apply_topmost()
                            self.root.lift()
                        self._refresh_target()
                    try:
                        self._refresh_apps()
                    except tk.TclError:
                        pass
                elif event == "topmost":
                    try:
                        self._apply_topmost_scan(payload)
                    except tk.TclError:
                        pass
                elif event == "chats":
                    try:
                        self._apply_conversations(payload)
                    except tk.TclError:
                        pass
                elif event == "action_done":
                    if self._conversation_scanning:
                        # 读库走的是独立线程，正常情况下不会卡在这里；真卡住了
                        # （比如磁盘掉线）也要把"正在读取"复位，不能一直转。
                        self._conversation_scanning = False
                        self.chat_status_var.set("读取没有完成")
                        try:
                            if hasattr(self, "chat_browser"):
                                self.chat_browser.show_error("读取没有完成，请重试。")
                        except tk.TclError:
                            pass
                elif event == "history":
                    try:
                        if self._log_mode == "history":
                            self._render_history()
                    except tk.TclError:
                        pass
        except queue.Empty:
            pass
        try:
            self._after_ids = [self.root.after(120, self._drain_events)]
        except tk.TclError:
            pass

    def log(self, level: str, message: str) -> None:
        level = level if level in {"info", "success", "warning", "error"} else "info"
        stamp = _dt.datetime.now().strftime("%H:%M:%S")
        line = f"{stamp}  {message}"
        self._log_lines.append((level, line))
        if len(self._log_lines) > 600:
            del self._log_lines[: len(self._log_lines) - 600]
        if hasattr(self, "log_text") and (self._log_filter in ("all", level)):
            try:
                follow = self.log_text.yview()[1] >= 0.999
                self.log_text.configure(state="normal")
                self.log_text.insert("end", line + "\n", level)
                self.log_text.configure(state="disabled")
                if follow:
                    self.log_text.see("end")
            except tk.TclError:
                pass
        self._set_status(message)
        try:
            with config.LOG_PATH.open("a", encoding="utf-8") as handle:
                handle.write(f"[{stamp}] {message}\n")
        except Exception:
            pass

    def _set_status(self, message: str) -> None:
        """状态栏只放一行结论，长句子折成单行并截断，避免变成一段说明文字。"""

        text = " ".join(str(message or "").split())
        if len(text) > 56:
            text = text[:55] + "…"
        self.status_var.set(text)

    # ------------------------------------------------------------------
    # 托盘
    # ------------------------------------------------------------------

    def _start_tray(self) -> None:
        """按设置起托盘图标。起不来就把开关拨回去，不装样子。"""

        wanted = bool(self.store.setting("tray_enabled", True))
        if not wanted:
            self.tray_var.set(False)
            return
        if self._tray is not None and self._tray.active:
            return
        tray = Tray(
            tooltip="CueRelay",
            on_activate=lambda: self.emit("tray_show", None),
            menu_provider=self._tray_menu,
            icon_path=config.ICON_PATH,
        )
        ok, reason = tray.start()
        if not ok:
            self._tray = None
            self.tray_var.set(False)
            self.store.update_settings(tray_enabled=False)
            self.log("warning", f"托盘图标没有起来：{reason}")
            return
        self._tray = tray
        self._update_tray_tip()

    def _stop_tray(self) -> None:
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass
            self._tray = None
        self._in_tray = False

    def _tray_menu(self) -> list:
        """托盘右键菜单。

        这个方法跑在托盘线程上，所以它只能读状态、往队列里丢事件——
        任何 tkinter 调用都会让托盘线程和界面线程撞在一起。
        """

        def emit(event: str) -> Any:
            return lambda: self.emit(event, None)

        busy = bool(self.scheduler is not None and self.scheduler.is_busy())
        paused = bool(self.scheduler is not None and self.scheduler.is_paused())
        items: list = [
            ("显示主窗口", emit("tray_show")),
            ("命令面板", emit("tray_palette")),
            None,
            ("启动 Codex", emit("tray_start_codex")),
            ("关闭 Codex", emit("tray_stop_codex")),
            None,
        ]
        if busy:
            items.append(("正在执行任务…", lambda: None))
        else:
            items.append(("立即运行第一个进行中任务", emit("tray_run_next")))
        items.append(("恢复定时任务" if paused else "暂停定时任务", emit("tray_pause")))
        items.append(None)
        # 鼠标点不动东西的时候，这条是唯一还能靠键盘走到的救援入口。
        items.append(("排查窗口抢点击", emit("tray_topmost")))
        items.append(None)
        items.append(("退出 CueRelay", emit("tray_quit")))
        return items

    def _update_tray_tip(self) -> None:
        if self._tray is None:
            return
        tasks = self.store.tasks()
        active = sum(1 for item in tasks if item.get("enabled"))
        parts = ["CueRelay"]
        if self.scheduler is not None and self.scheduler.is_paused():
            parts.append("已暂停")
        if self.scheduler is not None and self.scheduler.is_busy():
            parts.append("执行中")
        parts.append(f"{len(tasks)} 个任务")
        if active:
            parts.append(f"{active} 个启用")
        text = " · ".join(parts)
        # 每次刷新都发一条 NIM_MODIFY 太浪费，内容没变就不动它。
        if text == self._tray_tip:
            return
        self._tray_tip = text
        self._tray.set_tooltip(text)

    def _notify_tray(self, title: str, text: str, level: str = "info") -> None:
        if self._tray is not None:
            self._tray.notify(title, text, level)

    def _hide_to_tray(self, silent: bool = False) -> None:
        if self._tray is None:
            # 没有托盘图标还藏起来，就等于把窗口弄丢了。
            self._set_status("托盘图标没有启用，窗口保持显示")
            return
        try:
            self.root.withdraw()
        except tk.TclError:
            return
        self._in_tray = True
        if not silent and not self._tray_hinted:
            # 第一次收起时说一句，否则用户会以为程序被关掉了。
            self._tray_hinted = True
            self._notify_tray("CueRelay 仍在运行", f"定时任务照常执行。{HOTKEY_LABEL} 可随时唤出。")
        self._set_status("已收进托盘")

    def _restore_from_tray(self) -> None:
        """把窗口从托盘里叫回来。

        这里以前调 activate_window()，它会 BringWindowToTop + SetForegroundWindow
        + 睡一小会儿。那套在"窗口刚 withdraw 完"的时候不稳：系统要等窗口响应，
        等不到就卡满 5 秒，而且中途来一次鼠标点击才能放行——表现就是"点一下
        动一下"。用户点托盘图标这个动作本身已经给了我们前台权限，deiconify
        之后补一次重绘就够了。
        """

        self._in_tray = False
        try:
            self.root.deiconify()
            if str(self.root.state()) == "withdrawn":
                # 刚 withdraw 完马上 deiconify，Windows 偶尔不认这次恢复。
                self.root.wm_state("normal")
            self.root.lift()
            self._apply_topmost()
        except tk.TclError:
            return
        # 只重画自己的窗口，不碰别人的前台状态。
        if self.root_hwnd:
            winapi.repaint_window(self.root_hwnd)

    def _check_tray_failure(self) -> None:
        """任务失败、而且窗口收在托盘里时，弹一条气泡。

        窗口开着的时候界面上已经有红点和状态栏了，再弹气泡只是噪音。
        """

        if self._tray is None:
            return
        entries = self.store.history(1)
        if not entries:
            return
        entry = entries[0]
        entry_id = str(entry.get("id") or "")
        if entry_id == self._last_history_id:
            return
        self._last_history_id = entry_id
        if entry.get("ok") or not self._in_tray:
            return
        name = str(entry.get("task_name") or "任务")
        message = str(entry.get("message") or "执行失败")
        self._notify_tray("任务失败", f"{name}：{message}", "error")

    def _tray_run_next(self) -> None:
        """托盘菜单里的「立即运行」：挑第一个启用的发送类任务。

        这里不走 run_task()：那个方法在没有任务时会弹对话框，而窗口可能正
        收在托盘里，弹出来就是凭空跳出一个窗口。
        """

        candidates = [
            task for task in self.store.tasks() if task.get("enabled") and not is_lifecycle(task)
        ]
        if not candidates:
            self._set_status("没有可立即运行的提示词任务")
            return
        for task in candidates:
            if self.scheduler is not None and self.scheduler.trigger(str(task.get("id")), "manual"):
                self._set_status(f"正在执行：{task.get('name')}")
                return
        # 每一个都 trigger 失败，说明它们都在跑。
        self._set_status("任务都在执行中，稍后再试")

    def _toggle_pause(self) -> None:
        """暂停或恢复按时间触发的任务。手动执行不受影响。"""

        if self.scheduler is None:
            return
        paused = not self.scheduler.is_paused()
        self.scheduler.set_paused(paused)
        self.engine_var.set("调度已暂停" if paused else "调度运行中")
        self.log(
            "warning" if paused else "success",
            "定时任务已暂停，到点的任务不会补跑。" if paused else "定时任务已恢复。",
        )
        self._update_tray_tip()

    def _on_unmap(self, event: Any = None) -> None:
        """窗口被最小化时，按设置收进托盘。"""

        if event is not None and getattr(event, "widget", None) is not self.root:
            return
        if not bool(self.store.setting("minimize_to_tray", True)):
            return
        try:
            # withdraw 之后状态是 withdrawn，不是 iconic，所以这条不会自己
            # 触发自己，不会来回循环。
            if str(self.root.state()) != "iconic":
                return
        except tk.TclError:
            return
        if self._tray is None:
            return
        # 直接 withdraw 会和最小化动画抢时序，等一拍再收。
        try:
            self.root.after(10, lambda: self._hide_to_tray(silent=True))
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    # 关闭
    # ------------------------------------------------------------------

    def _request_close(self) -> None:
        """点关闭按钮时做什么，由设置决定。"""

        action = normalize_close_action(self.store.setting("close_action", "tray"))
        if action == "tray" and self._tray is None:
            # 没有托盘就无处可收，退化成退出，并且要问一句。
            action = "ask"
        if action == "tray":
            self._hide_to_tray()
            return
        if action == "minimize":
            try:
                self.root.iconify()
            except tk.TclError:
                pass
            return
        if action == "ask":
            # 两个按钮表达两件事：是 = 退出，否 = 留在托盘继续跑。
            leave = messagebox.askyesno(
                "关闭窗口",
                "退出 CueRelay？\n\n"
                "选「否」会收进托盘继续执行定时任务，"
                f"{HOTKEY_LABEL} 可随时唤出。",
                parent=self.root,
            )
            if leave:
                self._quit()
            else:
                self._hide_to_tray()
            return
        self._quit()

    def _on_close(self) -> None:
        self._request_close()

    def _quit(self) -> None:
        # 热键是注册在这个进程上的，进程退出系统会自动收回；这里先注销一次，
        # 是为了在窗口已经没了的情况下不让消息循环继续往界面线程丢事件。
        if self._hotkey is not None:
            try:
                self._hotkey.stop()
            except Exception:
                pass
            self._hotkey = None
        # 托盘图标必须自己撤：进程没了图标会留在通知区域，直到用户把鼠标
        # 移过去它才消失，看起来像程序没退干净。
        self._stop_tray()
        try:
            geometry = self.root.geometry()
            if geometry:
                self.store.update_settings(window_size=geometry)
        except Exception:
            pass
        for after_id in list(getattr(self, "_after_ids", [])):
            try:
                self.root.after_cancel(after_id)
            except Exception:
                pass
        self._after_ids = []
        if self._apps_poll_id:
            try:
                self.root.after_cancel(self._apps_poll_id)
            except Exception:
                pass
            self._apps_poll_id = None
        try:
            self.overlay.destroy()
        except Exception:
            pass
        if self.scheduler:
            self.scheduler.stop()
        try:
            self.root.destroy()
        except tk.TclError:
            pass
