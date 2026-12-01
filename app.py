#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据标注：四个独立功能挂在同一个本地网页上。"""

from __future__ import annotations

import os
import socket
import sys
import threading
import webbrowser
from pathlib import Path

from flask import Flask, jsonify, render_template, request
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from werkzeug.serving import run_simple

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import compat_video
import iphone_import
from nq_label.web_annotator import app as nq_label_app
from nq_name.web_namer import app as nq_name_app
from q_label.web_annotator import app as q_label_app
from q_name.web import app as q_name_app


class SlashFix:
    """挂载路径不带结尾斜杠时，把空 PATH_INFO 补成 /。"""

    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        if environ.get("PATH_INFO", "") == "":
            environ["PATH_INFO"] = "/"
        return self.app(environ, start_response)


home = Flask(
    "home",
    instance_path=str(ROOT / "instance"),
    template_folder=str(ROOT / "home" / "templates"),
    static_folder=str(ROOT / "home" / "static"),
    static_url_path="/home-static",
)


@home.get("/")
def index():
    return render_template("index.html")


@home.get("/compat/")
def compat_page():
    return render_template("compat.html")


@home.post("/api/compat/browse")
def compat_browse():
    try:
        path = compat_video.pick_folder()
    except RuntimeError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "path": path})


@home.post("/api/compat/scan")
def compat_scan():
    data = request.get_json(force=True) or {}
    folder = (data.get("folder") or "").strip()
    if not folder:
        return jsonify({"ok": False, "error": "先选文件夹"}), 400
    try:
        items = compat_video.scan_folder(folder)
    except FileNotFoundError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "items": items})


@home.post("/api/compat/convert")
def compat_convert():
    data = request.get_json(force=True) or {}
    file_path = (data.get("path") or "").strip()
    if not file_path:
        return jsonify({"ok": False, "error": "没有文件"}), 400
    try:
        result = compat_video.convert_file(file_path)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify(result)


@home.post("/api/compat/order/preview")
def compat_order_preview():
    data = request.get_json(force=True) or {}
    folder = (data.get("folder") or "").strip()
    if not folder:
        return jsonify({"ok": False, "error": "先选文件夹"}), 400
    try:
        result = iphone_import.plan(folder)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, **result})


@home.post("/api/compat/order/apply")
def compat_order_apply():
    data = request.get_json(force=True) or {}
    folder = (data.get("folder") or "").strip()
    if not folder:
        return jsonify({"ok": False, "error": "先选文件夹"}), 400
    try:
        result = iphone_import.apply(folder)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, **result})


@home.post("/api/compat/order/undo")
def compat_order_undo():
    data = request.get_json(force=True) or {}
    folder = (data.get("folder") or "").strip()
    if not folder:
        return jsonify({"ok": False, "error": "先选文件夹"}), 400
    try:
        result = iphone_import.undo(folder)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, **result})


application = DispatcherMiddleware(    home,
    {
        "/nq-name": SlashFix(nq_name_app),
        "/nq-label": SlashFix(nq_label_app),
        "/q-name": SlashFix(q_name_app),
        "/q-label": SlashFix(q_label_app),
    },
)


def ensure_tools() -> None:
    """网页打开前确认依赖和自带的剪切程序都在。缺了就退出，不打开浏览器。"""
    missing = []
    for name, module in (("opencv-python", "cv2"), ("Pillow", "PIL"), ("flask", "flask")):
        try:
            __import__(module)
        except ImportError:
            missing.append(name)
    ffmpeg = ""
    try:
        ffmpeg = compat_video.get_ffmpeg()
    except Exception:
        missing.append("imageio-ffmpeg")
    if "imageio-ffmpeg" not in missing and (not ffmpeg or not Path(ffmpeg).is_file()):
        missing.append("imageio-ffmpeg")
    if missing:
        print("工具还没准备好，网页不会打开。")
        print("缺少：" + "、".join(missing))
        print("请重新双击 run.bat（Mac 用 run.sh）；如果用的是 exe，请重新打包。")
        raise SystemExit(1)
    print("  剪切组件已就绪")


def main() -> None:
    if len(sys.argv) >= 5 and sys.argv[1] == "--pick-tk":
        from pick_path import pick_tk

        pick_tk(sys.argv[2], sys.argv[3], sys.argv[4])
        return
    ensure_tools()
    operator = "--operator" in sys.argv
    if operator and "PORT" not in os.environ:
        with socket.socket() as endpoint:
            endpoint.bind(("127.0.0.1", 0))
            port = endpoint.getsockname()[1]
    else:
        port = int(os.environ.get("PORT", "8780"))
    landing = "/nq-name/checklist/" if operator else "/"
    url = f"http://127.0.0.1:{port}{landing}"
    print(f"\n  数据标注: {url}")
    print("  1 非量化命名   /nq-name/")
    print("  2 非量化标注   /nq-label/")
    print("  3 量化命名     /q-name/")
    print("  4 量化标注     /q-label/")
    print("  iPhone 转码    /compat/\n")

    threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    run_simple("127.0.0.1", port, application, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
