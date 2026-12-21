"""Windows discovery and the optional Microsoft WebView2 bootstrapper."""
import configparser
import ctypes
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

if sys.platform == "win32":
    import winreg
else:
    winreg = None

import psutil


def regval(root, key, name=None, flags=0):
    if winreg is None:
        return ""
    try:
        with winreg.OpenKey(root, key, 0, winreg.KEY_READ | flags) as handle:
            return winreg.QueryValueEx(handle, name)[0]
    except OSError:
        return ""


def is_admin():
    """当前进程是不是管理员（写入被拒时用来决定要不要提示提权）。"""
    if sys.platform != "win32":
        return hasattr(os, "geteuid") and os.geteuid() == 0
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:                                         # noqa: BLE001
        return False


def documents(common=False):
    if sys.platform != "win32":
        return Path.home() / "Documents"
    buf = ctypes.create_unicode_buffer(32768)
    code = ctypes.windll.shell32.SHGetFolderPathW(None, 0x2e if common else 5, None, 0, buf)
    return Path(buf.value) if not code else Path.home() / "Documents"


def roots():
    if sys.platform == "darwin":
        home = Path.home()
        paths = [
            home / "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ",
            home / "Library/Application Support/QQ",
            home / "Documents/Tencent Files",
        ]
        return list(dict.fromkeys(paths))
    paths = [documents() / "Tencent Files"]
    for base in (documents(True) / "Tencent" / "QQ", documents() / "Tencent Files" / "All Users"):
        cfg = base / "UserDataInfo.ini"
        if not cfg.is_file():
            continue
        raw = cfg.read_bytes()
        for codec in ("utf-8-sig", "utf-16", "gb18030", "mbcs"):
            try:
                ini = configparser.ConfigParser(interpolation=None, strict=False)
                ini.read_string(raw.decode(codec))
                folder = ini.get("UserDataSet", "UserDataSavePath", fallback="").strip().strip('"')
                if folder:
                    paths.insert(0, Path(os.path.expandvars(folder)))
                break
            except (UnicodeError, configparser.Error):
                continue
    return list(dict.fromkeys(paths))


def find_stores(root_paths):
    found = {}
    for root in root_paths:
        root = Path(root)
        candidates = [root / "nt_msg.db", root / "nt_db/nt_msg.db", root / "nt_qq/nt_db/nt_msg.db"]
        for parent in (root, root / "Tencent Files"):
            try:
                for p in parent.iterdir():
                    if p.is_dir():
                        candidates.append(p / "nt_qq/nt_db/nt_msg.db")
                        candidates.append(p / "nt_db/nt_msg.db")
            except OSError:
                pass
        for p in candidates:
            try:
                if p.is_file():
                    p = p.resolve()
                    if p.parent.name == "nt_db" and p.parent.parent.name == "nt_qq":
                        account = p.parents[2].name
                    elif p.parent.name == "nt_db" and p.parent.parent.name.startswith("nt_qq_"):
                        account = p.parent.parent.name
                    else:
                        account = ""
                    found[str(p)] = {"path": str(p), "account": account, "size": p.stat().st_size}
            except OSError:
                continue
    return list(found.values())


def instances():
    result = []
    for proc in psutil.process_iter(["pid","name","exe","cmdline"], ad_value=None):
        try:
            i = proc.info
            name = (i["name"] or "").casefold()
            if sys.platform == "darwin":
                if name != "qq":
                    continue
            elif name != "qq.exe":
                continue
            if any(arg.startswith("--type=") for arg in (i["cmdline"] or [])):
                continue
            result.append({"pid": i["pid"], "path": i["exe"] or ""})
        except (psutil.Error, PermissionError):
            continue
    return result


def qq_path():
    if sys.platform == "darwin":
        candidates = [p["path"] for p in instances() if p["path"]]
        candidates.extend([
            "/Applications/QQ.app/Contents/MacOS/QQ",
            str(Path.home() / "Applications/QQ.app/Contents/MacOS/QQ"),
        ])
        return next((str(Path(p).resolve()) for p in candidates if Path(p).is_file()), "")
    candidates = [p["path"] for p in instances() if p["path"]]
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for flags in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            value = regval(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\QQ.exe", flags=flags)
            if value:
                candidates.append(value.strip('"'))
            for key in (r"SOFTWARE\Tencent\QQ", r"SOFTWARE\Tencent\NTQQ"):
                for field in ("Install","InstallPath","InstallDir"):
                    folder = regval(hive, key, field, flags)
                    if folder:
                        candidates += [str(Path(folder) / name) for name in ("QQ.exe", "Bin/QQ.exe")]
    for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = Path(os.environ.get(env, ""))
        candidates.extend(str(base / n) for n in ("Tencent/QQNT/QQ.exe","Tencent/QQ/QQ.exe","Tencent/QQ/Bin/QQ.exe","Programs/QQ/QQ.exe"))
    return next((str(Path(p).resolve()) for p in candidates if Path(p).is_file() and Path(p).name.casefold()=="qq.exe"), "")


def webview_installed():
    if sys.platform != "win32":
        return True
    key = r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    return any(re.match(r"^[1-9]\d*\.", str(regval(h, key, "pv", f))) for h in
               (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE) for f in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY))


def alert(text, flags=0x10):
    if sys.platform == "darwin":
        try:
            msg = str(text).replace("\\", "\\\\").replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e", f'display dialog "{msg}" with title "拾笺 · QQ 聊天记录" buttons {{"好"}} default button "好"'],
                check=False,
            )
            return 1
        except Exception:                                     # noqa: BLE001
            print(f"[拾笺] {text}", file=sys.stderr)
            return 1
    return ctypes.windll.user32.MessageBoxW(None, str(text), "拾笺 · QQ 聊天记录", flags)


def ensure_runtime():
    if webview_installed():
        return True
    if alert("此电脑缺少 Microsoft Edge WebView2 界面运行时。现在从微软下载并静默安装到当前用户吗？\n\nPython 和数据库引擎已内置。", 0x24) != 6:
        return False
    with tempfile.TemporaryDirectory(prefix="Shijian-WebView2-") as tmp:
        installer = Path(tmp) / "MicrosoftEdgeWebview2Setup.exe"
        with urllib.request.urlopen("https://go.microsoft.com/fwlink/p/?LinkId=2124703", timeout=60) as src:
            if not src.geturl().lower().startswith("https://"):
                raise ValueError("微软安装包下载地址未使用 HTTPS。")
            installer.write_bytes(src.read(12 << 20))
        check = ("$s=Get-AuthenticodeSignature -LiteralPath $env:SHIJIAN_WEBVIEW_SETUP; "
                 "if ($s.Status -ne 'Valid' -or $s.SignerCertificate.Subject -notmatch '(?:^|, )CN=Microsoft Corporation(?:,|$)') {exit 1}")
        ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        subprocess.run([str(ps), "-NoProfile","-NonInteractive","-Command",check], check=True,
                       env=dict(os.environ, SHIJIAN_WEBVIEW_SETUP=str(installer)), creationflags=subprocess.CREATE_NO_WINDOW, timeout=90)
        subprocess.run([str(installer), "/silent","/install"], check=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=900)
    if not webview_installed():
        raise RuntimeError("WebView2 尚不可用。请完成微软 WebView2 Evergreen Runtime 安装后重新打开。")
    return True

