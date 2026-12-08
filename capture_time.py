# -*- coding: utf-8 -*-
"""按视频内部记录的拍摄时间排序。

Windows 从 iPhone 拷视频时会把文件名打乱（SVMU7668.MOV 这种随机串），
名字里的先后信息就没了。拍摄时间写在文件内部，复制和改名都不会动它，
所以排序以它为准；只有连拍摄时间都读不到时，才退回按文件名排。

优先直接读 Apple 的拍摄时间元数据，其次读取 moov/mvhd 头。
内置解析读不到时间时，再通过 ffmpeg 读取容器元数据。
"""

from __future__ import annotations

import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

# QuickTime 时间戳的纪元是 1904-01-01 UTC。
_QT_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)
# 名字里带 A001_08131800_C005 这种戳的，直接用名字里的时间，不去读文件。
_A_STAMP_MIN_LEN = 8
_APPLE_DATE = b"com.apple.quicktime.creationdate"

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


def parse_creation_date(text: str) -> datetime:
    value = text.strip()
    if re.search(r"[+-]\d{4}$", value):
        value = f"{value[:-2]}:{value[-2:]}"
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _apple_creation_epoch(fp, meta_start: int, meta_end: int) -> float | None:
    # ISO meta has four version/flag bytes; some QuickTime meta boxes have none.
    for start in (meta_start + 4, meta_start):
        keys = _find_box(fp, b"keys", start, meta_end)
        values = _find_box(fp, b"ilst", start, meta_end)
        if not keys or not values:
            continue
        for index, (kind, key_start, key_end) in enumerate(_iter_boxes(fp, keys[0] + 8, keys[1]), 1):
            if kind != b"mdta" or key_end - key_start != len(_APPLE_DATE):
                continue
            fp.seek(key_start)
            if fp.read(len(_APPLE_DATE)) != _APPLE_DATE:
                continue
            entry = _find_box(fp, index.to_bytes(4, "big"), *values)
            data = _find_box(fp, b"data", *entry) if entry else None
            if data and 8 < data[1] - data[0] <= 256:
                fp.seek(data[0] + 8)
                try:
                    raw = fp.read(data[1] - data[0] - 8).decode("utf-8").rstrip("\x00")
                    parsed = parse_creation_date(raw)
                except (ValueError, UnicodeError):
                    continue
                if 2000 <= parsed.year <= 2100:
                    return parsed.timestamp()
    return None


def _read_movie_time(path: Path) -> float | None:
    try:
        size = path.stat().st_size
        if size < 32:
            return None
        with path.open("rb") as fp:
            moov = _find_box(fp, b"moov", 0, size)
            if not moov:
                return None
            user_data = _find_box(fp, b"udta", *moov)
            for container in (moov, user_data):
                if container:
                    meta = _find_box(fp, b"meta", *container)
                    recorded = _apple_creation_epoch(fp, *meta) if meta else None
                    if recorded is not None:
                        return recorded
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


def capture_epoch(path: Path, allow_ffmpeg: bool = True) -> float | None:
    """视频拍摄时刻（秒，可直接排序）；读不到返回 None。

    allow_ffmpeg=False 时不用 ffmpeg 兜底：标注页一次要排上百条视频，
    每条起一个 ffmpeg 子进程（还带超时）会把首屏拖死，读不到就按文件名排。
    """
    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), stat.st_mtime_ns, stat.st_size, allow_ffmpeg)
    with _lock:
        if key in _cache:
            return _cache[key]
    value = _read_movie_time(path)
    if value is None and allow_ffmpeg:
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
    if not match:
        return ""
    stamp = match.group(1)
    return stamp if int(stamp[:2]) < 24 and int(stamp[2:4]) < 60 and int(stamp[4:6]) < 60 else ""


def stamp_of(folder: Path, name: str) -> str:
    """给界面看的时间戳：优先名字里的，其次从文件读出来的本地时刻。"""
    stamp = name_stamp(name)
    if len(stamp) == _A_STAMP_MIN_LEN:
        return stamp
    epoch = capture_epoch(Path(folder) / name)
    if epoch is None:
        return ""
    return datetime.fromtimestamp(epoch).strftime("%H%M%S")


def order_key(folder: Path, name: str, allow_ffmpeg: bool = True) -> tuple:
    """排序键：名字里带戳的在前（按戳），其次按读出来的拍摄时间，最后按名字。"""
    folder = Path(folder)
    stamp = name_stamp(name)
    if len(stamp) == _A_STAMP_MIN_LEN:
        return (0, int(stamp) / 100, name.casefold())
    epoch = capture_epoch(folder / name, allow_ffmpeg=allow_ffmpeg)
    if epoch is not None:
        return (1, epoch, name.casefold())
    return (2, 0.0, name.casefold())


def sort_names(folder: Path, names: list[str], allow_ffmpeg: bool = True) -> list[str]:
    """按拍摄时间排；读不到时间的排在最后，按文件名兜底。"""
    folder = Path(folder)
    return sorted(names, key=lambda name: order_key(folder, name, allow_ffmpeg=allow_ffmpeg))


def missing_time(folder: Path, names: list[str]) -> list[str]:
    """这些视频读不到拍摄时间（只能按文件名排）。"""
    folder = Path(folder)
    return [name for name in names if order_key(folder, name)[0] == 2]
