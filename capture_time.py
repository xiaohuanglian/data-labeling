# -*- coding: utf-8 -*-
"""按视频内部记录的拍摄时间排序。

Windows 从 iPhone 拷视频时会把文件名打乱（SVMU7668.MOV 这种随机串），
名字里的先后信息就没了。拍摄时间写在文件内部，复制和改名都不会动它，
所以排序以它为准；只有连拍摄时间都读不到时，才退回按文件名排。

读法是直接解析 MP4/MOV 的 moov/mvhd 头（几毫秒一个），比每次开一个
ffmpeg 进程快得多；文件不规整、mvhd 里没有有效时间时，再退回
iphone_import.read_tags 用 ffmpeg 读。
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

# QuickTime 时间戳的纪元是 1904-01-01 UTC。
_QT_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)
# 名字里带 A001_08131800_C005 这种戳的，直接用名字里的时间，不去读文件。
_A_STAMP_MIN_LEN = 8

_cache: dict[tuple, float | None] = {}
_CACHE_LIMIT = 20000
_lock = threading.Lock()


def _iter_boxes(fp, start: int, end: int):
    """遍历 [start, end) 范围内的 box，产出 (类型, 内容起点, 内容终点)。"""
    pos = start
    while pos + 8 <= end:
        fp.seek(pos)
        head = fp.read(8)
        if len(head) != 8:
            return
        size = int.from_bytes(head[:4], "big")
        kind = head[4:]
        header = 8
        if size == 1:
            extra = fp.read(8)
            if len(extra) != 8:
                return
            size = int.from_bytes(extra, "big")
            header = 16
        elif size == 0:
            size = end - pos
        if size < header:
            return
        yield kind, pos + header, pos + size
        pos += size


def _find_box(fp, kind: bytes, start: int, end: int):
    for name, inner_start, inner_end in _iter_boxes(fp, start, end):
        if name == kind:
            return inner_start, inner_end
    return None


def _mvhd_seconds(fp, start: int) -> int | None:
    fp.seek(start)
    head = fp.read(4)
    if len(head) != 4:
        return None
    width = 8 if head[0] == 1 else 4
    fp.seek(start + 4)
    raw = fp.read(width)
    if len(raw) != width:
        return None
    return int.from_bytes(raw, "big")


def _local_from_seconds(seconds: int) -> float | None:
    if seconds <= 0:
        return None
    moment = _QT_EPOCH + timedelta(seconds=seconds)
    # 明显不合理的时间（0 或坏值）当读不到，别让它排到最前面。
    if moment.year < 2000 or moment.year > 2100:
        return None
    return moment.timestamp()


def _read_mvhd(path: Path) -> float | None:
    try:
        size = path.stat().st_size
        if size < 32:
            return None
        with path.open("rb") as fp:
            moov = _find_box(fp, b"moov", 0, size)
            if not moov:
                return None
            mvhd = _find_box(fp, b"mvhd", *moov)
            if not mvhd:
                return None
            seconds = _mvhd_seconds(fp, mvhd[0])
    except OSError:
        return None
    if not seconds:
        return None
    return _local_from_seconds(seconds)


def _read_with_ffmpeg(path: Path) -> float | None:
    try:
        from iphone_import import probe_created
    except Exception:
        return None
    try:
        probed = probe_created(path)
    except Exception:
        return None
    return probed[0] if probed else None


def capture_epoch(path: Path) -> float | None:
    """视频拍摄时刻（秒，可直接排序）；读不到返回 None。"""
    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _lock:
        if key in _cache:
            return _cache[key]
    value = _read_mvhd(path)
    if value is None:
        value = _read_with_ffmpeg(path)
    with _lock:
        if len(_cache) > _CACHE_LIMIT:
            _cache.clear()
        _cache[key] = value
    return value


def name_stamp(name: str) -> str:
    """名字里的 8 位拍摄戳，A001_08131800_C005 → 08131800。"""
    from iphone_import import RAW_STAMP_RE

    match = RAW_STAMP_RE.match(Path(name).name)
    return match.group(1) if match else ""


def stamp_of(folder: Path, name: str) -> str:
    """给界面看的时间戳：优先名字里的，其次从文件读出来的本地时刻。"""
    stamp = name_stamp(name)
    if len(stamp) == _A_STAMP_MIN_LEN:
        return stamp
    epoch = capture_epoch(Path(folder) / name)
    if epoch is None:
        return ""
    return datetime.fromtimestamp(epoch).strftime("%H%M%S")


def time_sort_value(folder: Path, name: str) -> float | None:
    """排序用的时间值：名字里有戳就用名字上的（不读文件），否则读文件。"""
    stamp = name_stamp(name)
    if len(stamp) == _A_STAMP_MIN_LEN:
        return float(f"{stamp[:2]}{stamp[2:4]}{stamp[4:6]}")
    return capture_epoch(Path(folder) / name)


def order_key(folder: Path, name: str) -> tuple:
    """排序键：名字里带戳的在前（按戳），其次按读出来的拍摄时间，最后按名字。"""
    folder = Path(folder)
    stamp = name_stamp(name)
    if len(stamp) == _A_STAMP_MIN_LEN:
        return (0, float(f"{stamp[:2]}{stamp[2:4]}{stamp[4:6]}"), name.casefold())
    epoch = capture_epoch(folder / name)
    if epoch is not None:
        return (1, epoch, name.casefold())
    return (2, 0.0, name.casefold())


def sort_names(folder: Path, names: list[str]) -> list[str]:
    """按拍摄时间排；读不到时间的排在最后，按文件名兜底。"""
    folder = Path(folder)
    return sorted(names, key=lambda name: order_key(folder, name))


def missing_time(folder: Path, names: list[str]) -> list[str]:
    """这些视频读不到拍摄时间（只能按文件名排）。"""
    folder = Path(folder)
    return [name for name in names if order_key(folder, name)[0] == 2]
