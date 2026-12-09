# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（macOS）：生成可以双击的「数据标注工具.app」。

和 Windows 那份（data_labeling.spec）的区别：
- 入口是 mac_launcher.py（管日志、重复启动、出错弹框），不是直接跑 app.py。
- 用 BUNDLE 打成 .app（双击即用），内部可执行文件仍用 ASCII 名，避免路径里有中文。
- 不收 tkinter（macOS 自带的 Python 不一定有，命令行选择窗口走 osascript）。
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_all

BASE = Path(SPECPATH).resolve()

# Flask/Jinja 的模板和前端静态文件必须一起打包，否则 .app 打开是空页。
DATA_DIRS = [
    "home/templates",
    "home/static",
    "nq_name/web_templates",
    "nq_name/web_static",
    "nq_label/web_templates",
    "nq_label/web_static",
    "q_name/web_templates",
    "q_name/web_static",
    "q_label/web_templates",
    "q_label/web_static",
]
datas = [(str(BASE / d), d) for d in DATA_DIRS if (BASE / d).exists()]

# imageio-ffmpeg 自带的 ffmpeg 二进制不在 Python 包里，必须显式收进来（macOS 是 ffmpeg-macos-*）。
imageio_datas, imageio_binaries, imageio_hidden = collect_all("imageio_ffmpeg")
datas += imageio_datas
binaries = imageio_binaries

hiddenimports = imageio_hidden + ["PIL", "PIL.Image"]

a = Analysis(
    [str(BASE / "mac_launcher.py")],
    pathex=[str(BASE)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DataLabeling",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="DataLabeling",
)

app = BUNDLE(
    coll,
    name="数据标注工具.app",
    icon=None,
    bundle_identifier="com.xiaohuanglian.datalabeling",
    info_plist={
        "CFBundleDisplayName": "数据标注工具",
        "CFBundleName": "数据标注工具",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "1",
        "LSMinimumSystemVersion": "11.0",
        "NSHighResolutionCapable": True,
        "LSApplicationCategoryType": "public.app-category.productivity",
        "NSRequiresAquaSystemAppearance": False,
    },
)
