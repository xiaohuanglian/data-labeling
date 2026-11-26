# -*- coding: utf-8 -*-
"""把乱名的 iPhone 视频按拍摄时间排回录制顺序。

Windows 从 iPhone 复制视频时会改文件名（变成随机串），顺序全乱。
名字救不回来，但拍摄时间在文件内部，复制和改名都不会动它。
所以这里读视频自己的拍摄时间，把每个机位文件夹里的原片改名成工具认的顺序名：

    A001_08131800_C001.MOV

A001 固定；中间 8 位是拍摄时刻 HHMMSS + 百分秒；_C### 按时间递增。
nq-name / q-name 本来就按这个顺序排序，改完顺序就对了。

注意：转码会清掉拍摄时间，所以整理顺序要在「iPhone 转码」之前做。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

from compat_video import VIDEO_EXTS, get_ffmpeg

RAW_STAMP_RE = re.compile(r"^A\d{3}_(\d{8})_C(\d+)", re.IGNORECASE)
PREFIX_RE = re.compile(r"^A\d{3}$", re.IGNORECASE)
# 拍摄时间优先取 iPhone 自己写的（带时区），没有再退回容器里的 UTC 时间。
CREATED_KEYS = ("com.apple.quicktime.creationdate", "creation_time")
NO_TIME_STAMP = "99999999"
SKIP_DIRS = {"iphone原片", "作废", "处理后视频", "_导入记录"}


def _ffmpeg_name(path: Path) -> tuple[str, Path | None]:
    """给 ffmpeg 一个能读的名字。调用时把工作目录切到文件所在目录，
    所以中文目录（D:\\采集\\…）不会进命令行；文件名本身不是 ASCII 时再建硬链接。"""
    if path.name.isascii():
        return path.name, None
    link = path.with_name(f".~order-src-{uuid.uuid4().hex}{path.suffix.lower()}")
    try:
        os.link(path, link)
        return link.name, link
    except OSError:
        return path.name, None


def _parse_iso(text: str) -> datetime:
    value = text.strip()
    if re.search(r"[+-]\d{4}$", value):
        value = f"{value[:-2]}:{value[-2:]}"
    if value.endswith("Z"):
        value = f"{value[:-1]}+00:00"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def read_tags(path: Path) -> dict[str, str]:
    target = path.resolve()
    name, link = _ffmpeg_name(target)
    try:
        proc = subprocess.run(
            [get_ffmpeg(), "-hide_banner", "-i", name],
            cwd=str(target.parent),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        text = proc.stderr or ""
    finally:
        if link is not None:
            try:
                link.unlink()
            except OSError:
                pass
    tags: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        left, _, right = line.partition(":")
        key = left.strip().lower()
        if key in CREATED_KEYS and key not in tags and right.strip():
            tags[key] = right.strip()
    return tags


def probe_created(path: Path) -> tuple[float, datetime, str] | None:
    """返回 (排序用的秒, 本地拍摄时间, 来源字段)；读不到返回 None。"""
    tags = read_tags(path)
    for key in CREATED_KEYS:
        raw = tags.get(key)
        if not raw:
            continue
        try:
            moment = _parse_iso(raw)
        except ValueError:
            continue
        return moment.timestamp(), moment.astimezone(), key
    return None


def _video_dirs(root: Path) -> list[Path]:
    found = []
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
        )
        here = Path(current)
        if any(Path(name).suffix.lower() in VIDEO_EXTS for name in filenames):
            found.append(here)
    return found


def _video_names(folder: Path) -> list[str]:
    return sorted(
        p.name
        for p in folder.iterdir()
        if p.is_file()
        and p.suffix.lower() in VIDEO_EXTS
        and not p.name.startswith(".")
        and not p.name.startswith("~$")
    )


def plan(folder: str, prefix: str = "A001") -> dict:
    """算出「谁改成什么名」，不碰文件。"""
    root = Path(folder).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"找不到文件夹：{folder}")
    prefix = (prefix or "A001").strip()
    if not PREFIX_RE.match(prefix):
        raise ValueError("前缀要写成 A001 这样（A 加三位数字）")
    prefix = prefix.upper()

    items: list[dict] = []
    warnings: list[str] = []
    dates: set[str] = set()
    unknown_total = 0

    for here in _video_dirs(root):
        names = _video_names(here)
        if not names:
            continue
        rel = here.relative_to(root)
        label = str(rel) if str(rel) != "." else "这一层"
        if any(RAW_STAMP_RE.match(name) for name in names):
            warnings.append(f"{label}：已经有 {prefix}_ 开头的名，按“整理过”跳过")
            continue

        rows: list[dict] = []
        unknown: list[str] = []
        for name in names:
            info = probe_created(here / name)
            if info is None:
                unknown.append(name)
                continue
            epoch, moment, source = info
            dates.add(moment.strftime("%Y-%m-%d"))
            rows.append({"old": name, "epoch": epoch, "moment": moment, "source": source})
        rows.sort(key=lambda row: (row["epoch"], row["old"]))
        unknown.sort()
        unknown_total += len(unknown)

        ordered = [(row["old"], row["moment"], row["moment"].strftime("%Y-%m-%d %H:%M:%S"), row["source"]) for row in rows]
        ordered += [(name, None, "", "") for name in unknown]
        for index, (old, moment, when, source) in enumerate(ordered, start=1):
            stamp = (
                f"{moment:%H%M%S}{moment.microsecond // 10000:02d}"
                if moment is not None
                else NO_TIME_STAMP
            )
            suffix = Path(old).suffix
            new = f"{prefix}_{stamp}_C{index:03d}{suffix}"
            items.append(
                {
                    "dir": str(rel),
                    "old": old,
                    "new": new,
                    "when": when,
                    "source": source,
                    "no_time": moment is None,
                }
            )
        if unknown:
            warnings.append(
                f"{label}：{len(unknown)} 个读不到拍摄时间，会排在最后——"
                + "、".join(unknown[:5])
                + ("…" if len(unknown) > 5 else "")
            )

    if len(dates) > 1:
        warnings.append(
            "这批视频跨了 " + "、".join(sorted(dates)) + " 这几天，跨零点的排序可能不准，先看一遍预览。"
        )
    changed = [item for item in items if item["old"] != item["new"]]
    return {
        "root": str(root),
        "items": items,
        "warnings": warnings,
        "changed": len(changed),
        "unknown": unknown_total,
    }


def _log_dir(root: Path) -> Path:
    path = root / "_导入记录"
    path.mkdir(exist_ok=True)
    return path


def apply(folder: str, prefix: str = "A001") -> dict:
    """真改名，并写一份可以撤销的记录。"""
    result = plan(folder, prefix)
    root = Path(result["root"])
    todo = [item for item in result["items"] if item["old"] != item["new"]]
    if not todo:
        return {"root": str(root), "renamed": 0, "log": "", "warnings": result["warnings"]}

    for item in todo:
        src = root / item["dir"] / item["old"]
        dst = root / item["dir"] / item["new"]
        if not src.is_file():
            raise FileNotFoundError(f"文件不见了：{src}")
        if dst.exists() and not dst.samefile(src):
            raise FileExistsError(f"已经有同名文件，没有覆盖：{dst}")

    staged: list[tuple[dict, Path, Path]] = []
    for item in todo:
        src = root / item["dir"] / item["old"]
        tmp = src.with_name(f".~order-{uuid.uuid4().hex}{src.suffix}")
        src.rename(tmp)
        staged.append((item, tmp, src.with_name(item["new"])))
    for item, tmp, dst in staged:
        tmp.rename(dst)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_path = _log_dir(root) / f"顺序导入-{stamp}.json"
    payload = {
        "root": str(root),
        "created": datetime.now().isoformat(timespec="seconds"),
        "items": [
            {
                "dir": item["dir"],
                "old": item["old"],
                "new": item["new"],
                "when": item["when"],
                "source": item["source"],
            }
            for item in todo
        ],
    }
    log_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "root": str(root),
        "renamed": len(todo),
        "log": str(log_path),
        "warnings": result["warnings"],
    }


def latest_log(folder: str) -> Path | None:
    root = Path(folder).expanduser().resolve()
    log_dir = root / "_导入记录"
    if not log_dir.is_dir():
        return None
    logs = sorted(log_dir.glob("顺序导入-*.json"))
    return logs[-1] if logs else None


def undo(folder: str) -> dict:
    """把最近一次改名退回去。"""
    root = Path(folder).expanduser().resolve()
    log_path = latest_log(folder)
    if log_path is None:
        raise FileNotFoundError("这个文件夹里没有导入记录，退不回去")
    payload = json.loads(log_path.read_text(encoding="utf-8"))
    entries = payload.get("items") or []
    for entry in entries:
        cur = root / entry["dir"] / entry["new"]
        old = root / entry["dir"] / entry["old"]
        if cur.is_file() and old.exists() and not old.samefile(cur):
            raise FileExistsError(f"原来的名字又被占用了，没有改名：{old}")
    restored = 0
    skipped = 0
    for entry in reversed(entries):
        cur = root / entry["dir"] / entry["new"]
        old = root / entry["dir"] / entry["old"]
        if not cur.is_file():
            skipped += 1
            continue
        cur.rename(old)
        restored += 1
    log_path.rename(log_path.with_name(log_path.stem + "-已撤销" + log_path.suffix))
    return {"root": str(root), "restored": restored, "skipped": skipped}
