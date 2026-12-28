"""可重复的 Tk 界面回归测试。使用临时数据，不启动调度、托盘和热键。"""
import sys
import tempfile
import tkinter as tk
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cuerelay_app import winapi, config, codexdb, imaging
from cuerelay_app.store import TaskStore
from cuerelay_app.ui.app import App
from cuerelay_app.ui.widgets import ScrollArea, dispatch_wheel


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


def check_layout(root, app):
    # 只截本测试的临时窗口。无截图参数时只测控件边界。
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if out:
        out.mkdir(exist_ok=True, parents=True)
    record = codexdb.ThreadRecord(
        id="00000000-0000-0000-0000-000000000123", title="项目 6 · 详情区排版和滚动测试",
        full_title="请保留所有文字。包含换行、数字 123 和路径 /docs/history/ 。\n" * 40 + "最后一行 · END",
        subtitle="", project="workspace_tools", cwd="E:\\workspace" + "\\project-history"*11,
        created=1790000000, updated=1790000100, turns=14, tokens=74100000, model="model-6.3-example")
    app.chat_browser.show_library(codexdb.Library(threads=[record]), animate=False)
    def shot(name):
        if not out:
            return
        hwnd = winapi.root_window(root.winfo_id())
        bitmap = imaging._render(hwnd, winapi.get_client_rect(hwnd))
        assert bitmap, name
        (out / (app.theme.mode+"-"+name+".png")).write_bytes(bitmap.to_png(920, 740)[0])
    for size in (880, 1180, 1480):
        root.geometry("%dx%d" % (app.theme.px(size), app.theme.px(620 if size == 880 else 820)))
        for view in app.views:
            app.show_view(view)
            root.update()
            if view == "chats":
                pane = app.chat_browser.detail
                pane.scroll.scroll_to_top()
                root.update()
                assert pane._excerpt_body.cget("text") == record.full_title
                assert pane._fields["cwd"][1].cget("text") == record.cwd
                assert pane.scroll.canvas.yview()[1] < .99
                assert all(btn.winfo_ismapped() for btn in pane._copy_buttons.values())
                shot(f"{size}-chats-top")
                pane.scroll.canvas.yview_moveto(1)
                root.update()
                bottom = pane._excerpt_body.winfo_rooty() + pane._excerpt_body.winfo_height()
                assert pane.scroll.winfo_rooty() < bottom <= pane.actions.winfo_rooty(), (size,bottom,pane.actions.winfo_rooty())
                assert pane._excerpt_body.winfo_height() >= pane._excerpt_body.winfo_reqheight()
            for w in descendants(app.views[view]):
                if isinstance(w, tk.Label) and w.winfo_ismapped() and w.winfo_reqwidth() > w.winfo_width()+10:
                    raise AssertionError((size, view, str(w.cget("text"))[:16], w.winfo_reqwidth(), w.winfo_width()))
            shot(f"{size}-{view}")
        print(size, "x 6 pages, END visible")


def main():
    winapi.set_dpi_awareness()
    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        for method in ("_start_hotkey", "_start_tray", "scan_conversations",
                       "_autodetect_v2ray", "_start_scheduler"):
            stack.enter_context(patch.object(App, method))
        stack.enter_context(patch.object(config, "LOG_PATH", Path(directory) / "test.log"))
        store = TaskStore(Path(directory) / "test.json")
        for n in range(24):
            store.add(dict(name=f"任务 {n}", content="示例", enabled=False))
        root = tk.Tk()
        stack.callback(root.destroy)
        errors = []
        root.report_callback_exception = lambda *args: errors.append(args)
        app = App(root, store)
        app.scheduler = None
        with patch("cuerelay_app.apps.codex_app") as factory:
            spec = factory.return_value
            spec.launch_target.return_value = "test"
            card = app.app_cards["codex"]
            button = card["buttons"]["启动"]
            for state, label in (("未运行", "启动"), ("在后台", "恢复窗口"),
                                 ("已最小化", "恢复窗口"), ("运行中", "切到前台")):
                spec.presence.return_value = (state, "text_3")
                app._refresh_apps()
                assert card["status"].cget("text") == state
                assert button.label.cget("text") == label
            app._opening_target = True
            app._refresh_apps()
            assert not button._enabled
            app._opening_target = False
        app._refresh_apps()
        assert button._enabled
        root.title("CueRelay · 临时界面测试")
        root.geometry("%dx%d" % (app.theme.px(980), app.theme.px(600)))
        root.update()
        check_layout(root, app)
        root.geometry("%dx%d" % (app.theme.px(980), app.theme.px(600)))
        root.update()
        for view, panel in app.views.items():
            app.show_view(view)
            root.update()
            areas = [item for item in descendants(panel) if isinstance(item, ScrollArea)]
            for area in areas:
                if not area.winfo_viewable():
                    continue
                bar = area.scrollbar
                assert bar.winfo_ismapped() and bar.winfo_width() >= 9, view
                if area.canvas.yview()[1] < 1:
                    event = SimpleNamespace(widget=bar, x_root=bar.winfo_rootx()+2,
                                            y_root=bar.winfo_rooty()+8, delta=-120)
                    assert dispatch_wheel(event) == "break", view
                    root.update()
                    assert area.canvas.yview()[0] > 0, view
                    root.tk.call(*root.tk.splitlist(bar.cget("command")), "moveto", 1)
                    root.update()
                    assert area.canvas.yview()[1] >= .999, view
                    area.scroll_to_top()
            print(view, len(areas), "OK")
        app.show_view("tasks")
        root.update()
        assert app.editor_scroll.canvas.yview()[1] < 1
        assert app.prompt_area.scrollbar.winfo_ismapped()
        app.prompt_area.set("短文字")
        root.update()
        app.prompt_area.text.event_generate("<MouseWheel>", delta=-120)
        root.update()
        assert app.editor_scroll.canvas.yview()[0] > 0
        app.prompt_area.set("长文字\n" * 80)
        root.update()
        app.prompt_area.scrollbar.event_generate("<MouseWheel>", delta=-120)
        root.update()
        assert app.prompt_area.text.yview()[0] > 0
        app.show_view("log")
        for n in range(65):
            app.log("info", str(n))
        root.update()
        app.log_text.yview_moveto(.25)
        root.update()
        app.log("info", "新日志")
        root.update()
        assert app.log_text.yview()[1] < .95
        app._on_log_mode("history")
        root.update()
        assert app.history_scroll.scrollbar.winfo_ismapped()
        app.show_view("tasks")
        root.update()
        original = app.selected_id
        other = next(t["id"] for t in store.tasks() if t["id"] != original)
        app.prompt_area.set("临时内容")
        app.retry_var.set("4")
        app.editor_scroll.canvas.yview_moveto(.24)
        root.update()
        y = app.editor_scroll.canvas.yview()[0]
        app.show_view("settings")
        app.show_view("tasks")
        root.update()
        assert app.prompt_area.get() == "临时内容"
        app.select_task(other)
        app.toggle_task(original)
        app.select_task(original)
        assert app.enabled_var.get() == store.get(original)["enabled"]
        root.update()
        assert app.retry_var.get() == "4" and app.prompt_area.get() == "临时内容"
        assert abs(app.editor_scroll.canvas.yview()[0] - y) < .01
        assert store.get(original)["content"] == "示例"
        app.new_task()
        app.name_var.set("未保存")
        app.select_task(other)
        app.new_task()
        assert app.name_var.get() == "未保存"
        app.snippet_area.set("片段草稿")
        app._on_theme_change("dark" if app.theme.mode == "light" else "light")
        root.update()
        assert app.snippet_area.get() == "片段草稿" and app.name_var.get() == "未保存"
        check_layout(root, app)
        assert not errors, errors
        print("drafts, scroll position, theme OK")


if __name__ == "__main__":
    main()
