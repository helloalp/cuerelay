"""离线回放用户给出的窗口截图。仅此工具用 Pillow 解码图片，主程序不依赖它。

python tools/replay_layout.py image.png [preview.png]
不激活目标、不使用真实任务库和剪贴板、不注入输入。
"""
import sys
import tkinter as tk
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cuerelay_app import winapi, imaging, locator, vision
from cuerelay_app.ui.calibrate import CalibrationDialog
from cuerelay_app.ui.theme import Theme


def main():
    from PIL import Image
    with Image.open(sys.argv[1]) as source:
        image = source.convert("RGBA")
    bitmap = imaging.Bitmap(*image.size, image.tobytes("raw", "BGRA"))
    frame = locator.Frame(0, dict(left=0, top=0, width=bitmap.width, height=bitmap.height), bitmap)
    winapi.set_dpi_awareness()
    root = tk.Tk()
    try:
        root.geometry("1x1+0+0")
        theme = Theme("light", winapi.get_system_dpi())
        theme.detect_fonts(root)
        root.update()
        dialog = CalibrationDialog(root, theme, {}, dict(title="离线截图回放", hwnd=0),
                                   frame, lambda: frame, lambda *_: None)
        dialog.save_button.set_enabled(False)
        dialog.save_button.set_text("只读")
        dialog._save = lambda: None
        dialog.update()
        print("bounds", vision.detect_chat_bounds(bitmap), "composer", dialog.composer, dialog.source,
              "button", dialog.kind, dialog.send, "search", dialog.search)
        print("errors", dialog.errors)
        if len(sys.argv) > 2:
            hwnd = winapi.root_window(dialog.winfo_id())
            shot = imaging._render(hwnd, winapi.get_client_rect(hwnd))
            assert shot
            Path(sys.argv[2]).write_bytes(shot.to_png(1280, 1280)[0])
    finally:
        root.destroy()


if __name__ == "__main__":
    main()
