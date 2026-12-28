# -*- coding: utf-8 -*-
"""目标应用的生命周期：检测、启动、前置、关闭。

CueRelay 要替用户"把 Codex 拉起来再发消息"，就必须自己管应用的开关：

- Codex 是 MSIX 包，不能按 exe 路径直接启动（WindowsApps 目录受保护），
  要走 `shell:AppsFolder\\<包族名>!<AppId>`。包族名可以从进程路径反推：
  安装目录是 `<Name>_<Version>_<Arch>__<PublisherId>`，而包族名是
  `<Name>_<PublisherId>`，所以不需要额外查询。
- Electron 应用点关闭往往只是收进托盘，进程还在。要真的退出得再终止进程。
- 窗口可能被收进托盘（不可见但句柄还在），此时先 ShowWindow 再前置，
  比重新启动一个新实例快得多，也不会丢状态。
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from . import config, winapi



def _log_nothing(_level: str, _message: str) -> None:
    pass


# ---------------------------------------------------------------------------
# MSIX 辅助
# ---------------------------------------------------------------------------


def family_from_install_path(path: str) -> str:
    """从 MSIX 安装路径反推包族名。

    `...\\WindowsApps\\OpenAI.Codex_26.1029.7803.0_x64__2p2nqsd0c76g0\\app\\ChatGPT.exe`
    → `OpenAI.Codex_2p2nqsd0c76g0`
    """

    for part in Path(path or "").parts:
        if "__" not in part:
            continue
        head, publisher = part.rsplit("__", 1)
        if not publisher or "_" not in head:
            continue
        name = head.split("_", 1)[0]
        if name:
            return f"{name}_{publisher}"
    return ""


def aumid_from_install_path(path: str, app_id: str = "App") -> str:
    family = family_from_install_path(path)
    return f"{family}!{app_id}" if family else ""


# ---------------------------------------------------------------------------
# 应用描述
# ---------------------------------------------------------------------------


@dataclass
class AppSpec:
    """一个可开关的应用。path 用于桌面程序，aumid 用于 MSIX。"""

    key: str
    label: str
    process: str
    aumid: str = ""
    path: str = ""
    path_contains: str = ""
    app_id: str = "App"
    log: Any = field(default=_log_nothing, repr=False, compare=False)

    # -- 状态 ----------------------------------------------------------

    def processes(self) -> list[dict[str, Any]]:
        if not self.process:
            return []
        return winapi.find_processes(self.process, self.path_contains)

    def running(self) -> bool:
        return bool(self.processes())

    def windows(self, include_hidden: bool = True) -> list[dict[str, Any]]:
        if not self.process:
            return []
        found = winapi.windows_for_process(self.process, self.path_contains, include_hidden)
        # 可见的排前面：收进托盘时句柄还在，但用户要的是那个能看见的窗口。
        # 工具窗口排到最后：Codex 常驻一个 1225x2115 的 TOOLWINDOW，比主窗口
        # 还大，按面积排序会把它当主窗口，之后每一步都在往空气里点。
        if self.key == "codex" and not found:
            # 兼容主程序名为 Codex.exe 的安装，只认 GUI，排除 resources 下的 CLI。
            found = [item for item in winapi.windows_for_process("Codex", CODEX_FOLDER, include_hidden)
                     if str(item.get("process_path", "")).casefold().endswith(r"\app\codex.exe")]
        if self.key == "target" and self.path:
            found = [item for item in found if os.path.normcase(item.get("process_path") or "") == os.path.normcase(self.path)]
        active = winapi.foreground_window()
        found.sort(
            key=lambda item: (
                winapi.is_tool_window(int(item["hwnd"])),
                not item.get("visible", True),
                bool(item.get("cloaked")),
                not bool(item.get("visible") or item.get("minimized")),
                item["hwnd"] != active,
                not bool(item.get("title")),
                -int(item["rect"]["width"]) * int(item["rect"]["height"]),
            )
        )
        return found

    def window(self, include_hidden: bool = False) -> Optional[dict[str, Any]]:
        """能真正操作的窗口。

        工具窗口不算：它有标题、有尺寸，但用户看不见也点不进去，拿它当目标
        只会一直失败。找不到主窗口时返回 None，界面上就会显示「在后台」，
        而不是让用户以为程序好了。
        """

        for item in self.windows(include_hidden):
            if not winapi.is_tool_window(int(item["hwnd"])):
                return item
        return None

    def status(self) -> str:
        window = self.window()
        if window is not None:
            return "已最小化" if window.get("minimized") else "运行中"
        if self.running():
            return "在后台"
        return "未运行"

    def presence(self) -> tuple[str, str]:
        """窗口此刻"在不在眼前"，返回 (状态, 语气)。

        光看"进程在跑"不够。窗口可能被别的程序整个盖住——这时它照样能被识别
        和写入（走离屏渲染），但用户的点击会落到挡着它的那个程序上。这两种
        情况要分开说，否则用户会以为程序坏了。
        """

        window = self.window()
        if window is None:
            return ("在后台", "warning") if self.running() else ("未运行", "text_3")
        if window.get("minimized"):
            return "已最小化", "warning"
        hwnd = int(window.get("hwnd") or 0)
        if not hwnd:
            return "运行中", "success"
        rect = winapi.get_client_rect(hwnd)
        if rect and rect["width"] > 8 and rect["height"] > 8:
            # 状态页本身覆盖目标是正常的。只在状态展示中忽略本进程，
            # 真正截图和点击仍检查目标是否可见。
            if winapi.exposed_ratio(hwnd, ignore_pid=os.getpid()) < 0.6:
                return "运行中 · 被遮挡", "warning"
        return "运行中", "success"

    # -- 启动 ----------------------------------------------------------

    def launch_target(self) -> str:
        aumid = self.aumid or (aumid_from_install_path(self.path, self.app_id) if self.path else "")
        if aumid:
            return f"shell:AppsFolder\\{aumid}"
        return self.path

    def launch(self) -> bool:
        target = self.launch_target()
        if not target:
            self.log("error", f"没有配置 {self.label} 的启动方式。")
            return False
        if not winapi.shell_open(target):
            self.log("error", f"启动 {self.label} 失败：系统拒绝了这次启动请求。")
            return False
        self.log("info", f"已请求启动 {self.label}。")
        return True

    # -- 前置 ----------------------------------------------------------

    def ensure_visible(self, timeout: float = 40.0, poll: float = 0.5) -> Optional[dict[str, Any]]:
        """先恢复已有主窗口，重新枚举，再按需发送一次系统激活请求。"""
        deadline = time.monotonic() + max(.5, timeout)
        tried = set()
        requested = False
        reason = "尚未出现主窗口"
        while time.monotonic() < deadline:
            if winapi.input_desktop_active() is False:
                self.log("error", "当前桌面无法接收输入，已停止前置。")
                return None
            candidates = [item for item in self.windows(True)
                          if not winapi.is_tool_window(int(item["hwnd"]))]
            window = next((item for item in candidates if item["hwnd"] not in tried), None)
            if window:
                hwnd = int(window["hwnd"])
                tried.add(hwnd)
                state = window_state(window)
                self.log("info", f"{self.label} · {state} · HWND={hwnd} · 尝试前置")
                if not window.get("visible", True):
                    # 恢复卡住的进程不能阻塞整个调度线程。
                    winapi._bounded_call(winapi.show_window, .8, hwnd, winapi.SW_RESTORE)
                if self._bring_forward(hwnd):
                    current = winapi.window_by_hwnd(hwnd)
                    if (current and current.get("visible") and winapi.foreground_window() == hwnd
                            and (not window.get("pid") or winapi.window_pid(hwnd) == window["pid"])):
                        self.log("info", f"{self.label} 已在前台 · HWND={hwnd}")
                        return current
                reason = self._diagnose(hwnd) or "未取得前台焦点"
                self.log("warning", f"{self.label} 前置未完成 · {reason}，重新枚举主窗口。")
                continue
            if not requested:
                self.log("info", f"{self.label} · 匹配进程 {len(self.processes())} 个 · "
                         f"主窗口 {len(candidates)} 个 · 检查系统启动入口")
                # 普通 exe 可能多开。MSIX 的应用标识可请求系统唤醒已有实例。
                if candidates and not self.aumid:
                    break
                if not self.launch():
                    return None
                requested = True
                tried.clear()
            elif candidates:
                # 已有句柄在启动过程中仍可能被替换，短暂等待新句柄。
                deadline = min(deadline, time.monotonic()+2.0)
                for item in candidates:
                    if item["hwnd"] == winapi.foreground_window() and item.get("visible"):
                        return item
            time.sleep(max(.05, min(poll, max(0, deadline-time.monotonic()))))
        self.log("error", f"{self.label} 未就绪 · {reason} · 候选窗口 {len(tried)} 个。")
        return None

    def wait_healthy(
        self, hwnd: int, timeout: float = 3.0, poll: float = 0.3
    ) -> tuple[bool, str]:
        """等窗口进入可用状态；超时就把最后一次的病因带回去。

        "窗口在前台"和"窗口能用"是两件事。刚起来的 Chromium 会先摆出一个
        只有边框的窗口，再花一两秒把界面画上去；显卡驱动被重置的时候，窗口
        虽然还在，消息循环却停了。这两种情况下 `ensure_visible()` 都会报
        成功——因为它的判据只有"存在且在前台"。

        这里补的是那一步：能响应、没被藏起来、没被盖住、客户区确实有内容。
        """

        hwnd = int(hwnd)
        deadline = time.monotonic() + max(0.0, float(timeout))
        reason = "窗口状态未知"
        while True:
            ok, detail = winapi.window_health(hwnd)
            if ok:
                return True, ""
            reason = detail or reason
            if time.monotonic() >= deadline:
                return False, reason
            time.sleep(max(0.05, poll))

    @staticmethod
    def _diagnose(hwnd: int) -> str:
        """失败时说出是哪一种失败，而不是一句"没反应"。"""

        try:
            _ok, reason = winapi.window_health(int(hwnd))
        except Exception:
            return "无法读取窗口状态"
        return reason or "窗口响应正常，但系统未授予前台焦点"

    @staticmethod
    def _bring_forward(hwnd: int, attempts: int = 2) -> bool:
        """切前台。刚 ShowWindow 出来的窗口有时第一次切不过去，隔一下再试。"""

        for index in range(max(1, attempts)):
            if winapi.ensure_foreground(hwnd):
                return True
            if index + 1 < attempts:
                time.sleep(0.35)
        return False

    # -- 关闭 ----------------------------------------------------------

    def close(self, force: bool = True, timeout: float = 8.0, poll: float = 0.4) -> bool:
        """关闭应用。先请求正常退出，进程还在就终止。

        Electron 应用的"关闭"通常只是收进托盘，进程和内存都还在，
        所以定时关闭必须能做到真的退出，否则这个功能没有意义。
        """

        if not self.running():
            return True

        for window in self.windows(include_hidden=True):
            winapi.close_window(int(window["hwnd"]))
        if self._wait_exit(min(timeout, 4.0), poll):
            return True

        if not force:
            return False
        pids = [int(item["pid"]) for item in self.processes()]
        if not pids:
            return True
        self.log("info", f"{self.label} 没有自己退出，正在结束 {len(pids)} 个进程。")
        for pid in pids:
            winapi.terminate_process(pid)
        return self._wait_exit(timeout, poll)

    def _wait_exit(self, timeout: float, poll: float) -> bool:
        deadline = time.time() + max(0.4, timeout)
        while time.time() < deadline:
            if not self.running():
                return True
            time.sleep(poll)
        return not self.running()

    def wait_running(self, timeout: float = 25.0, poll: float = 0.4) -> bool:
        """等进程起来。托盘类程序（v2rayN）没有主窗口，只能看进程。"""

        deadline = time.time() + max(2.0, timeout)
        while time.time() < deadline:
            if self.running():
                return True
            time.sleep(poll)
        return self.running()


# ---------------------------------------------------------------------------
# 具体应用
# ---------------------------------------------------------------------------

# 已知的 Codex 包族名（从安装目录反推失败时的兜底）。
CODEX_AUMID = "OpenAI.Codex_2p2nqsd0c76g0!App"
CODEX_PROCESS = "ChatGPT"
CODEX_FOLDER = "windowsapps\\openai.codex_"
V2RAY_PROCESS = "v2rayN"


def codex_app(settings: dict[str, Any], log: Any = _log_nothing) -> AppSpec:
    """Codex。AUMID 优先用设置里的，其次从运行中的进程路径反推。"""

    aumid = str(settings.get("codex_aumid") or "").strip()
    if not aumid:
        for item in winapi.find_processes(CODEX_PROCESS, CODEX_FOLDER):
            derived = aumid_from_install_path(str(item.get("path") or ""))
            if derived:
                aumid = derived
                break
    return AppSpec(
        key="codex",
        label="Codex",
        process=CODEX_PROCESS,
        aumid=aumid or CODEX_AUMID,
        path_contains=CODEX_FOLDER,
        log=log,
    )


def window_state(info: dict[str, Any]) -> str:
    if info.get("cloaked"):
        return "系统隐藏"
    if info.get("minimized"):
        return "已最小化"
    if info.get("hidden") or not info.get("visible", True):
        return "在后台"
    return "前台" if info["hwnd"] == winapi.foreground_window() else "已打开"


def target_app(settings: dict[str, Any], log: Any = _log_nothing) -> AppSpec:
    path = str(settings.get("target_path") or "").strip()
    if path:
        stem = Path(path).stem
        return AppSpec(key="target", label=stem, process=stem, path=path, log=log)
    return codex_app(settings, log)


def managed_target(settings: dict[str, Any]) -> bool:
    words = winapi.parse_keywords(str(settings.get("target_keywords") or ""))
    defaults = winapi.parse_keywords(config.TARGET_DEFAULT_KEYWORDS)
    return bool(settings.get("target_path")) or set(words).issubset(defaults)


def recover_target(settings: dict[str, Any], log: Any = _log_nothing, timeout: float = 20.0) -> dict[str, Any]:
    if not settings.get("auto_launch_target", True):
        raise RuntimeError("未能恢复窗口，自动拉起已关闭。")
    if not managed_target(settings):
        raise RuntimeError("没有匹配自定义关键词的窗口，未配置对应启动路径。")
    spec = target_app(settings, log)
    window = spec.ensure_visible(timeout)
    if window is None:
        raise RuntimeError(f"{spec.label} 未能取得前台，请查看本次窗口检查日志。")
    return window


def locate_target(
    settings: dict[str, Any], exclude_hwnd: int = 0, log: Any = _log_nothing,
    include_hidden: bool = False,
) -> Optional[dict[str, Any]]:
    """设置页、预览和调度共用的只读查找。默认目标优先验证应用包，忽略同名网页。"""
    locked = int(settings.get("target_window_hwnd") or 0)
    title = str(settings.get("target_window_title") or "").strip()
    process = str(settings.get("target_window_process") or "").casefold()
    words = winapi.parse_keywords(str(settings.get("target_keywords") or ""))
    if managed_target(settings):
        spec = target_app(settings, log)
        candidates = [i for i in spec.windows(include_hidden)
                      if i["hwnd"] != exclude_hwnd and not winapi.is_tool_window(i["hwnd"])
                      and i.get("pid") != os.getpid()]
        if not candidates:
            return None
        if locked:
            for item in candidates:
                if item["hwnd"] == locked:
                    return item
            log("warning", "锁定句柄已经失效，在同一应用内重新定位。")
        if title:
            for item in candidates:
                if item["title"] == title:
                    return item
        return candidates[0]
    if locked:
        info = winapi.window_by_hwnd(locked)
        if (info and locked != exclude_hwnd and winapi.window_pid(locked) != os.getpid()
                and not winapi.is_tool_window(locked) and (include_hidden or info["visible"] or info["minimized"])
                and (not process or info["process_name"].casefold() == process)
                and (process or not title or info["title"] == title)):
            return info
        log("warning", "原锁定窗口已失效或身份改变，重新查找。")
    if title:
        info = winapi.find_window_by_title(title, exclude_hwnd=exclude_hwnd)
        if info and (not process or info["process_name"].casefold() == process):
            return info
    return winapi.find_target_window(words, exclude_hwnd=exclude_hwnd,
                                    title_hint=settings.get("target_title", ""),
                                    process_hint=settings.get("target_process", ""))


def v2ray_app(settings: dict[str, Any], log: Any = _log_nothing) -> AppSpec:
    return AppSpec(
        key="v2ray",
        label="v2rayN",
        process=V2RAY_PROCESS,
        path=str(settings.get("v2ray_path") or "").strip(),
        log=log,
    )


# ---------------------------------------------------------------------------
# 自动探测
# ---------------------------------------------------------------------------

_SKIP_DIRS = {
    "windows",
    "windowsapps",
    "winsxs",
    "$recycle.bin",
    "system volume information",
    "node_modules",
    "appdata",
    "programdata",
}


def _registry_candidates(name_hint: str) -> list[str]:
    """从卸载表里找 DisplayIcon / InstallLocation。"""

    found: list[str] = []
    try:
        import winreg
    except ImportError:
        return found
    roots = (
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for hive, subkey in roots:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                count = winreg.QueryInfoKey(key)[0]
                for index in range(count):
                    try:
                        child = winreg.EnumKey(key, index)
                        with winreg.OpenKey(key, child) as entry:
                            try:
                                display = str(winreg.QueryValueEx(entry, "DisplayName")[0] or "")
                            except OSError:
                                continue
                            if name_hint.lower() not in display.lower():
                                continue
                            for value in ("DisplayIcon", "InstallLocation"):
                                try:
                                    raw = str(winreg.QueryValueEx(entry, value)[0] or "")
                                except OSError:
                                    continue
                                raw = raw.strip().strip('"').split(",")[0]
                                if raw:
                                    found.append(raw)
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def _shallow_scan(filename: str, roots: list[Path], depth: int = 2) -> str:
    """在给定根目录下浅层找文件。深度小、跳过系统目录，不会拖太久。"""

    target = filename.lower()
    queue: list[tuple[Path, int]] = [(root, 0) for root in roots if root.is_dir()]
    while queue:
        folder, level = queue.pop(0)
        try:
            for entry in os.scandir(folder):
                try:
                    if entry.is_file() and entry.name.lower() == target:
                        return entry.path
                    if level < depth and entry.is_dir() and entry.name.lower() not in _SKIP_DIRS:
                        queue.append((Path(entry.path), level + 1))
                except OSError:
                    continue
        except OSError:
            continue
    return ""


def detect_v2ray_path() -> str:
    """找 v2rayN.exe。

    顺序：运行中的进程 → 注册表 → 常见目录 → 非系统盘浅扫。
    以管理员身份运行时普通权限读不到进程路径，所以不能只靠第一条。
    """

    for item in winapi.find_processes(V2RAY_PROCESS):
        path = str(item.get("path") or "")
        if path.lower().endswith(".exe") and Path(path).exists():
            return path

    for candidate in _registry_candidates("v2ray"):
        path = Path(candidate)
        if path.is_dir():
            exe = path / "v2rayN.exe"
            if exe.exists():
                return str(exe)
        elif path.name.lower() == "v2rayn.exe" and path.exists():
            return str(path)

    home = Path(os.environ.get("USERPROFILE") or "")
    local = Path(os.environ.get("LOCALAPPDATA") or "")
    common = [
        home / "Desktop",
        home / "Downloads",
        home / "Documents",
        local,
        Path("C:/Program Files"),
        Path("C:/Program Files (x86)"),
        Path("C:/v2rayN"),
        Path("D:/v2rayN"),
        Path("E:/v2rayN"),
    ]
    for folder in common:
        if not folder.is_dir():
            continue
        exe = folder / "v2rayN.exe"
        if exe.exists():
            return str(exe)

    # 非系统盘浅扫：v2rayN 通常放在自建的 tools/programs 目录里。
    roots: list[Path] = []
    for drive in "DEFGH":
        root = Path(f"{drive}:/")
        if root.is_dir():
            roots.append(root)
    roots.extend([home / "Desktop", home / "Downloads"])
    return _shallow_scan("v2rayN.exe", roots, depth=2)


def looks_like_exe(path: str) -> bool:
    return bool(path) and path.lower().endswith(".exe") and Path(path).exists()


def ensure_proxy(
    settings: dict[str, Any],
    log: Any = _log_nothing,
    timeout: float = 25.0,
) -> tuple[bool, str]:
    """确保代理先起来。返回 (是否就绪, 说明)。

    v2rayN 通常需要管理员权限，普通权限启动会弹一次 UAC；这是系统行为，
    用户点过之后才真正开始监听端口，所以这里只等到进程出现，不去等窗口。
    """

    spec = v2ray_app(settings, log)
    if spec.status() != "未运行":
        return True, "v2rayN 已经在运行"
    if not spec.path:
        return False, "还没有绑定 v2rayN 的路径"
    if not spec.launch():
        return False, "启动 v2rayN 失败"
    if spec.wait_running(timeout):
        log("info", "v2rayN 已启动。")
        return True, "v2rayN 已启动"
    return False, "v2rayN 没有起来（可能需要管理员权限）"


def start_codex(
    settings: dict[str, Any],
    log: Any = _log_nothing,
    timeout: float = 40.0,
    settle: float = 3.0,
) -> Optional[dict[str, Any]]:
    """把 Codex 拉到前台：先确保代理，再确保窗口，最后确认窗口真的能用。

    最后一步不能省。`ensure_visible` 只认"窗口存在且在前台"，可"在前台"和
    "能用"是两件事——进程假死、显卡驱动重置、界面还没画完，它一律看不出来，
    照样报成功。返回的窗口字典里带一个 health 字段说明体检结果，调用方据此
    决定是报"已就绪"还是报"窗口无响应"。
    """

    if bool(settings.get("launch_v2ray_first", True)):
        ok, message = ensure_proxy(settings, log)
        if not ok:
            log("warning", f"代理没有就绪：{message}。仍尝试启动 Codex。")
    spec = codex_app(settings, log)
    window = spec.ensure_visible(timeout)
    if window is None:
        return None
    healthy, reason = spec.wait_healthy(int(window["hwnd"]), settle)
    window["health"] = {"ok": healthy, "reason": reason}
    return window


def tidy_path(text: str) -> str:
    """用户手填的路径可能带引号、前后空格。"""

    value = str(text or "").strip().strip('"').strip("'")
    return re.sub(r"\s+", " ", value) if "\n" in value else value


# ---------------------------------------------------------------------------
# 开机自启
# ---------------------------------------------------------------------------

AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "CueRelay"


def autostart_command() -> str:
    """开机启动的命令行。

    优先用 pythonw.exe：用 python.exe 的话每次开机都会多一个黑色控制台窗口，
    而这个程序本来就不需要控制台。
    """

    import sys

    exe = Path(sys.executable)
    windowless = exe.with_name("pythonw.exe")
    launcher = windowless if windowless.exists() else exe
    script = Path(__file__).resolve().parent.parent / "cuerelay.py"
    return f'"{launcher}" "{script}"'


def autostart_enabled() -> bool:
    try:
        import winreg
    except ImportError:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, AUTOSTART_NAME)
            return bool(str(value or "").strip())
    except OSError:
        return False


def set_autostart(enabled: bool) -> tuple[bool, str]:
    """写 / 删 HKCU 的 Run 项。返回 (是否成功, 失败原因)。

    用 HKCU 而不是 HKLM：不需要管理员权限，也只影响当前用户。
    """

    try:
        import winreg
    except ImportError:
        return False, "当前系统没有 winreg 模块"
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            if enabled:
                winreg.SetValueEx(
                    key, AUTOSTART_NAME, 0, winreg.REG_SZ, autostart_command()
                )
            else:
                try:
                    winreg.DeleteValue(key, AUTOSTART_NAME)
                except FileNotFoundError:
                    pass
        return True, ""
    except OSError as exc:
        return False, str(exc)
