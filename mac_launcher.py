#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mac 双击版（数据标注工具.app）的入口。

为什么要多这一层：
- 双击 .app 没有终端窗口，出错时用户什么都看不到 → 写「运行日志.txt」+ 弹一个说人话的框。
- 同一个工具被双击第二次时不要起两份 → 先探测 8780 上是不是自己，是就直接打开浏览器。
- 打包成窗口程序后 sys.stdout 可能是 None，任何 print 都会炸 → 换成写日志的假流。
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from urllib.request import urlopen

DEFAULT_PORT = 8780
HOME = Path.home() / "Documents" / "动作采集标注"


def log_path() -> Path:
    return HOME / "运行日志.txt"


def write_log(text: str) -> None:
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        with log_path().open("a", encoding="utf-8") as handle:
            handle.write(text if text.endswith("\n") else text + "\n")
    except OSError:
        pass


def alert(message: str) -> None:
    """没有终端窗口，出问题只能弹框；框里给日志路径，方便回传。"""
    write_log(message)
    try:
        subprocess.run(
            ["osascript", "-e",
             'display dialog "%s" buttons {"好"} default button "好" with title "数据标注工具"'
             % message.replace("\\", "/").replace('"', "'")[:600]],
            timeout=60,
        )
    except Exception:
        pass


class LogStream:
    """窗口程序里 stdout 是 None，把 print 接到日志文件上。"""

    def write(self, text: str) -> None:
        if text and text.strip():
            write_log(text.rstrip())

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


def port_busy(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.6)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def already_running(port: int) -> bool:
    try:
        with urlopen("http://127.0.0.1:%d/" % port, timeout=2) as response:
            body = response.read(6000).decode("utf-8", "replace")
        return "动作采集" in body or "数据标注" in body
    except Exception:
        return False


def free_port(start: int = DEFAULT_PORT) -> int:
    for port in range(start, start + 20):
        if not port_busy(port):
            return port
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def main() -> int:
    if sys.stdout is None:
        sys.stdout = LogStream()
    if sys.stderr is None:
        sys.stderr = LogStream()
    write_log("===== %s 启动 =====" % time.strftime("%Y-%m-%d %H:%M:%S"))

    if port_busy(DEFAULT_PORT) and already_running(DEFAULT_PORT):
        url = "http://127.0.0.1:%d/" % DEFAULT_PORT
        write_log("已经在跑了（端口 %d），直接把浏览器打开" % DEFAULT_PORT)
        webbrowser.open(url)
        return 0

    port = free_port()
    os.environ["PORT"] = str(port)
    write_log("本次用端口 %d，日志：%s" % (port, log_path()))

    root = Path(__file__).resolve().parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        import app as tool

        tool.main()
    except SystemExit as exc:
        if exc.code:
            alert("工具没起来：缺少运行组件。\n日志：%s" % log_path())
        return int(exc.code or 0)
    except Exception as exc:  # noqa: BLE001
        import traceback

        write_log(traceback.format_exc())
        alert("工具启动失败：%s\n详细日志：%s" % (exc, log_path()))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
