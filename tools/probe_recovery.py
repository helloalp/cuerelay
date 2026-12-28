"""用本测试进程自己的 Tk 窗口验证前台恢复，不启动外部应用。"""
import os
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cuerelay_app import apps, winapi


def main():
    winapi.set_dpi_awareness()
    if winapi.input_desktop_active() is not True:
        raise RuntimeError("未检测到可交互桌面")
    root = tk.Tk()
    root.title("CueRelay · 本地恢复测试")
    root.geometry("540x320")
    tk.Label(root, text="仅检查此测试窗口的最小化与恢复").pack(expand=True)
    root.update()
    hwnd = winapi.root_window(root.winfo_id())
    assert winapi.window_pid(hwnd) == os.getpid()
    spec = apps.AppSpec("fixture", "模拟应用", Path(sys.executable).stem, log=print)
    original = spec.windows
    def own(include_hidden=True):
        return [w for w in original(include_hidden)
                if w["hwnd"] == hwnd and w["pid"] == os.getpid()]
    try:
        with patch.object(spec, "windows", side_effect=own), patch.object(spec, "launch", return_value=False) as launch:
            for state in ("normal", "iconic", "withdrawn"):
                root.state("normal")
                root.update()
                root.state(state)
                root.update()
                before = own()
                print(state, [(w["visible"],w["minimized"],w["hidden"]) for w in before])
                assert before and (state == "normal" or not before[0]["visible"])
                results = []
                thread = threading.Thread(target=lambda: results.append(spec.ensure_visible(4, .1)),daemon=True)
                thread.start()
                start = time.monotonic()
                while thread.is_alive() and time.monotonic()-start < 9:
                    root.update()
                    time.sleep(.01)
                assert results and results[0] and results[0]["hwnd"] == hwnd, (state,results)
                assert winapi.foreground_window() == hwnd and winapi.is_window_visible(hwnd)
                assert not winapi.is_minimized(hwnd)
                launch.assert_not_called()
                print(state, "OK")
    finally:
        root.destroy()


if __name__ == "__main__":
    main()
