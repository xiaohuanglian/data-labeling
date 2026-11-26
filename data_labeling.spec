# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：生成单文件 DataLabeling.exe。"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_all

BASE = Path(SPECPATH).resolve()

# Flask/Jinja 的模板和前端静态文件必须一起打包，否则 exe 打开是空页。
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

# imageio-ffmpeg 自带的 ffmpeg 二进制不在 Python 包里，必须显式收进来。
imageio_datas, imageio_binaries, imageio_hidden = collect_all("imageio_ffmpeg")
datas += imageio_datas
binaries = imageio_binaries

hiddenimports = imageio_hidden + ["tkinter", "tkinter.filedialog", "PIL", "PIL.Image"]

a = Analysis(
    [str(BASE / "app.py")],
    pathex=[str(BASE)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="DataLabeling",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
