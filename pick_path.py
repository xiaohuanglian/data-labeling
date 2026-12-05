# -*- coding: utf-8 -*-
"""选文件夹。macOS 用系统对话框，Windows 用系统文件夹窗口并提到最前。"""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys
import tempfile


def clean_user_path(raw: str) -> str:
    text = (raw or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        text = text[1:-1].strip()
    text = text.rstrip("/\\")
    if len(text) == 2 and text[1] == ":":
        text += "\\"
    return text


def pick_folder(prompt: str) -> str:
    return _pick(prompt, kind="dir")


def pick_file(prompt: str) -> str:
    return _pick(prompt, kind="file")


def _pick(prompt: str, kind: str) -> str:
    if sys.platform == "darwin":
        return _pick_mac(prompt, kind)
    if sys.platform == "win32":
        return _pick_windows(prompt, kind)
    raise RuntimeError("没有打开文件夹窗口")


def _pick_mac(prompt: str, kind: str) -> str:
    safe = prompt.replace("\\", "\\\\").replace('"', '\\"')
    if kind == "dir":
        script = f'POSIX path of (choose folder with prompt "{safe}")'
    else:
        script = f'POSIX path of (choose file with prompt "{safe}" of type {{"csv"}})'
    result = subprocess.run(
        ["osascript", "-e", script],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not (result.stdout or "").strip():
        stderr = (result.stderr or "").strip()
        if (
            not stderr
            or "User canceled" in stderr
            or "用户已取消" in stderr
            or "(-128)" in stderr
        ):
            raise RuntimeError("没有选择文件夹")
        raise RuntimeError(stderr)
    return result.stdout.strip().rstrip("/")


_TK_PICK = r"""
import sys
from tkinter import Tk, filedialog
title = sys.argv[1]
kind = sys.argv[2]
root = Tk()
root.withdraw()
try:
    root.attributes("-topmost", True)
except Exception:
    pass
root.update()
if kind == "dir":
    path = filedialog.askdirectory(title=title, parent=root) or ""
else:
    path = filedialog.askopenfilename(
        title=title,
        parent=root,
        filetypes=[("CSV", "*.csv"), ("所有文件", "*.*")],
    ) or ""
root.destroy()
sys.stdout.buffer.write(str(path).encode("utf-8"))
"""


def pick_tk(prompt: str, kind: str, out_path: str) -> None:
    """打包成 exe 后，由同一个程序用 --pick-tk 调起 Tk 选择框。"""
    from tkinter import Tk, filedialog

    root = Tk()
    root.withdraw()
    try:
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        root.update()
        if kind == "dir":
            path = filedialog.askdirectory(title=prompt, parent=root) or ""
        else:
            path = filedialog.askopenfilename(
                title=prompt,
                parent=root,
                filetypes=[("CSV", "*.csv"), ("所有文件", "*.*")],
            ) or ""
    finally:
        root.destroy()
    with open(out_path, "w", encoding="utf-8") as handle:
        handle.write(str(path))


_PS_PICK = r"""
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::None
$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.Show()
$owner.Activate()
try {
  Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class PickForeground {
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, IntPtr ProcessId);
  [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
  [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr hWnd);
  public static void Steal(IntPtr hWnd) {
    uint fore = GetWindowThreadProcessId(GetForegroundWindow(), IntPtr.Zero);
    uint cur = GetCurrentThreadId();
    if (fore != 0 && fore != cur) AttachThreadInput(fore, cur, true);
    BringWindowToTop(hWnd);
    SetForegroundWindow(hWnd);
    if (fore != 0 && fore != cur) AttachThreadInput(fore, cur, false);
  }
}
"@
  [PickForeground]::Steal($owner.Handle) | Out-Null
} catch {
  # 抢不到前台不影响弹窗，继续
}
$chosen = ""
try {
  if ($env:PICK_KIND -eq "file") {
    $dialog = New-Object System.Windows.Forms.OpenFileDialog
    try { $dialog.Title = $env:PICK_TITLE } catch { }
    $dialog.Filter = "CSV (*.csv)|*.csv|All (*.*)|*.*"
    if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { $chosen = $dialog.FileName }
  } else {
    $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
    try { $dialog.Description = $env:PICK_TITLE } catch { }
    $dialog.RootFolder = [System.Environment+SpecialFolder]::MyComputer
    if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { $chosen = $dialog.SelectedPath }
  }
} finally {
  $owner.Close()
}
if ($chosen) {
  $utf8 = New-Object System.Text.UTF8Encoding $false
  [System.IO.File]::WriteAllText($env:PICK_OUT, $chosen, $utf8)
}
"""


_PS_PICK_COM = r"""
$ErrorActionPreference = "Stop"
$shell = New-Object -ComObject Shell.Application
$folder = $shell.BrowseForFolder(0, $env:PICK_TITLE, 65, 17)
$chosen = ""
if ($folder -ne $null) { $chosen = $folder.Self.Path }
if ($chosen) {
  $utf8 = New-Object System.Text.UTF8Encoding $false
  [System.IO.File]::WriteAllText($env:PICK_OUT, $chosen, $utf8)
}
"""


def _pick_windows(prompt: str, kind: str) -> str:
    path, failed, detail = _pick_windows_powershell(prompt, kind)
    if failed:
        tk_path = _pick_windows_tk(prompt, kind)
        if tk_path is None:
            raise RuntimeError(
                "打不开系统选择窗口。请直接把路径粘进输入框：在资源管理器里打开那个文件夹，"
                "点一下地址栏、复制，再粘回来。"
                + (f"（技术信息：{detail}）" if detail else "")
            )
        path = tk_path
    path = clean_user_path(path or "")
    if not path:
        raise RuntimeError("没有选择文件夹")
    return path


def _powershell_exe() -> str:
    found = shutil.which("powershell.exe") or shutil.which("powershell")
    if found:
        return found
    fallback = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32", "WindowsPowerShell", "v1.0", "powershell.exe",
    )
    return fallback if os.path.isfile(fallback) else "powershell.exe"


def _decode_console(raw: bytes) -> str:
    if not raw:
        return ""
    for encoding in ("utf-8", "mbcs"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _clean_ps_detail(text: str) -> str:
    """PowerShell 的报错有时是 CLIXML（带 _x000D_ 和 XML 标签），先洗成人看的。"""
    text = re.sub(r"_x000[0-9A-Fa-f]_", " ", text)
    text = re.sub(r"<[^>]*>", " ", text)
    return " ".join(text.split())[-400:]


def _hidden_startupinfo():
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return info


def _pick_windows_tk(prompt: str, kind: str) -> str | None:
    if getattr(sys, "frozen", False):
        fd, out_path = tempfile.mkstemp(prefix="pick-tk-", suffix=".txt")
        os.close(fd)
        try:
            result = subprocess.run(
                [sys.executable, "--pick-tk", prompt, kind, out_path],
                check=False,
                capture_output=True,
                startupinfo=_hidden_startupinfo(),
            )
            if result.returncode != 0:
                return None
            with open(out_path, encoding="utf-8") as handle:
                return handle.read()
        except OSError:
            return None
        finally:
            try:
                os.remove(out_path)
            except OSError:
                pass
    result = subprocess.run(
        [sys.executable, "-c", _TK_PICK, prompt, kind],
        check=False,
        capture_output=True,
        startupinfo=_hidden_startupinfo(),
    )
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", "replace")


def _pick_windows_powershell(prompt: str, kind: str) -> tuple[str, bool, str]:
    """返回 (路径, 是否失败, 失败详情)。取消选择时路径为空、失败为假。

    便携包里的 Python 没有 tkinter，Windows 上能弹窗的只剩 PowerShell，所以这里试两套：
    先 WinForms 的文件夹对话框，失败（老版 .NET 缺属性、被策略拦等）再退回 Shell.Application。
    两套都走 -EncodedCommand，避免多行脚本被命令行引号拆坏。
    """
    detail = ""
    scripts = [_PS_PICK] if kind == "file" else [_PS_PICK, _PS_PICK_COM]
    for script in scripts:
        path, failed, why = _run_ps_pick(script, prompt, kind)
        if not failed:
            return path, False, ""
        detail = why or detail
    return "", True, detail


def _run_ps_pick(script: str, prompt: str, kind: str) -> tuple[str, bool, str]:
    fd, out_path = tempfile.mkstemp(prefix="pick-folder-", suffix=".txt")
    os.close(fd)
    env = os.environ.copy()
    env["PICK_TITLE"] = prompt
    env["PICK_KIND"] = kind
    env["PICK_OUT"] = out_path
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        result = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-EncodedCommand", encoded],
            check=False,
            capture_output=True,
            env=env,
            stdin=subprocess.DEVNULL,
            startupinfo=_hidden_startupinfo(),
        )
    except OSError as exc:
        try:
            os.remove(out_path)
        except OSError:
            pass
        return "", True, f"启动 PowerShell 失败：{exc}"
    text = ""
    try:
        with open(out_path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        text = ""
    try:
        os.remove(out_path)
    except OSError:
        pass
    if result.returncode != 0 and not text.strip():
        detail = _decode_console(result.stderr or result.stdout or b"")
        return "", True, _clean_ps_detail(detail)
    return text, False, ""
