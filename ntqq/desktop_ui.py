"""Shared desktop interface and native diagnostic-log save dialog."""
import os
import tempfile
from pathlib import Path

import webview


def has_plus(ui):
    # Only the Plus spec ships this directory. Renaming the EXE is harmless.
    return (ui.parent / "ui_plus" / "home.html").is_file()


def window_title(plus):
    return "拾笺 Plus · QQ 与微信聊天记录" if plus else "拾笺 · QQ 聊天记录"


def render(ui, archive=False, *, plus=None):
    plus = not archive and (has_plus(ui) if plus is None else plus)
    layout = ui.parent / "ui_plus" if plus else ui
    template = (ui / "index.html").read_text("utf-8-sig")
    template = template.replace("<!--TITLE-->", window_title(plus))
    for name in ("home", "wechat_header"):
        fragment = (layout / f"{name}.html").read_text("utf-8-sig")
        template = template.replace(f"<!--{name.upper()}-->", fragment)
    if archive or plus:
        edition = "archive" if archive else "plus"
        template = template.replace('<html lang="zh-CN">', f'<html lang="zh-CN" data-reader="{edition}">')
    vendor = ui / "vendor"
    sprites = []
    for path in sorted(vendor.glob("*.svg")):
        body = path.read_text("utf-8-sig").split(">", 1)[1].rsplit("</svg>", 1)[0]
        sprites.append(f'<symbol id="i-{path.stem}" viewBox="0 0 16 16">{body}</symbol>')
    styles = [ui / name for name in ("style.css", "log.css", "settings.css")]
    scripts = [ui / name for name in ("log.js", "app.js", "settings.js", "wechat.js")]
    if plus:
        template = template.replace("<!--BANNER-->", (layout / "banner.svg").read_text("utf-8-sig"))
        sprites.append((layout / "symbols.svg").read_text("utf-8-sig"))
        styles.append(layout / "plus.css")
        scripts.extend([layout / "plus.js", layout / "wechat.js"])
    else:
        styles.append(ui / "wechat.css")
    design = "\n".join(path.read_text("utf-8-sig") for path in styles)
    script = "\n".join(path.read_text("utf-8-sig") for path in scripts)
    return (template.replace("/*BOOTSTRAP*/",(vendor / "bootstrap.min.css").read_text("utf-8-sig"))
            .replace("/*DESIGN*/",design).replace("<!--SPRITES-->","".join(sprites))
            .replace("/*APP*/",script))


def save_log(window, text):
    if not isinstance(text,str):
        raise ValueError("日志内容无效。")
    selected = window.create_file_dialog(webview.FileDialog.SAVE, save_filename="拾笺运行日志.txt",
                                         file_types=("文本文件 (*.txt)",))
    if not selected:
        return False
    path = Path(selected if isinstance(selected,str) else selected[0])
    if path.suffix.lower() != ".txt":
        raise ValueError("请选择 .txt 文件。")
    fd, tmp = tempfile.mkstemp(prefix=".shijian-log-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig") as stream:
            stream.write(text)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return True

