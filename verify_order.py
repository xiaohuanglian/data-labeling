# -*- coding: utf-8 -*-
"""检查一个文件夹里的视频，页面按什么顺序排、每个的拍摄时间读到了没有。

用法（Windows 上一样）：
    python verify_order.py D:\\采集\\P001

只读不写：不改名、不转码。给同事验收用——如果某个视频这行显示「读不到」，
那个视频就会排在最后，需要人工核。
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from capture_time import capture_epoch, sort_names
from iphone_import import VIDEO_EXTS, _video_dirs


def format_time(epoch: float | None) -> str:
    if epoch is None:
        return "读不到"
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


def describe(folder: Path) -> int:
    names = [
        p.name
        for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS
    ]
    if not names:
        return 0
    ordered = sort_names(folder, names)
    print(f"\n{folder}（{len(ordered)} 个视频，从上到下就是页面的顺序）")
    missing = 0
    for index, name in enumerate(ordered, start=1):
        epoch = capture_epoch(folder / name)
        if epoch is None:
            missing += 1
        print(f"  {index:>3}. {name:<28} {format_time(epoch)}")
    if missing:
        print(f"  ！有 {missing} 个读不到拍摄时间，它们排在最后，需要人工核对。")
    else:
        print("  ✓ 全部读到了拍摄时间。")
    return missing


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python verify_order.py <文件夹>")
        return 2
    root = Path(sys.argv[1]).expanduser()
    if not root.is_dir():
        print(f"找不到文件夹: {root}")
        return 2
    folders = _video_dirs(root) or ([root] if root.is_dir() else [])
    total_missing = sum(describe(folder) for folder in folders)
    print("\n结论:", "有视频读不到拍摄时间，见上面标注。" if total_missing else "这个文件夹里的顺序可信。")
    return 1 if total_missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
