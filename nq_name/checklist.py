"""Read the field checklist and prepare a non-destructive naming batch."""
from __future__ import annotations

import csv
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

from capture_time import capture_epoch
import compat_video
from compat_video import export_playable, get_ffmpeg, media_duration
from nq_name.schema import normalize_subject, parse_stem

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
MISSING_SOURCE = "missing"
FORM_HEADERS = {"计划序", "组别 / 机位", "动作范式", "视频命名", "实拍侧", "实拍序"}
VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v", ".avi", ".mkv", ".webm"}
CAMERA_PAIRS = {"C0": "C180", "C180": "C0", "C90": "C270", "C270": "C90"}
CAMERA_CODE = re.compile(r"C(?:270|180|90|0)\b")
# 判定"这两个目录是不是同一场录的"时用中位数 ± 这个窗口。两台手机手动开录，同一号差个十几秒
# 很常见，所以不能要求时间差极差 ≤ 2 秒 —— 那会把正常的一整场判成"对不上"。
PAIR_WINDOW_SECONDS = 60
PHONE_NAMES = ("主机位", "相对机位")


BATCH_MANIFEST = "标注批次.json"


def sheet_rows(data: bytes, sheet_name="现场清单") -> dict[int, dict[str, str]]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as book:
            workbook = ET.fromstring(book.read("xl/workbook.xml"))
            sheet = next((s for s in workbook.iter(NS + "sheet") if s.get("name") == sheet_name), None)
            if sheet is None:
                raise ValueError(f"工作簿缺少「{sheet_name}」工作表")
            rels = ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))
            target = next(r.get("Target") for r in rels if r.get("Id") == sheet.get(REL + "id"))
            target = target.lstrip("/") if target.startswith("/") else posixpath.normpath("xl/" + target)
            document = ET.fromstring(book.read(target))
            shared = []
            if "xl/sharedStrings.xml" in book.namelist():
                shared = ["".join(t.text or "" for t in s.iter(NS + "t"))
                          for s in ET.fromstring(book.read("xl/sharedStrings.xml"))]
    except (zipfile.BadZipFile, ET.ParseError, KeyError, StopIteration, TypeError) as exc:
        raise ValueError("无法读取 Excel，请使用现场清单的 .xlsx 文件") from exc

    rows = {}
    for row in document.iter(NS + "row"):
        cells = {}
        for c in row.findall(NS + "c"):
            key = c.attrib["r"].rstrip("0123456789")
            raw = c.findtext(NS + "v") or ""
            if c.get("t") == "s":
                raw = shared[int(raw)]
            elif c.get("t") == "inlineStr":
                raw = "".join(t.text or "" for t in c.iter(NS + "t"))
            cells[key] = raw.strip()
        rows[int(row.attrib["r"])] = cells
    return rows


def read_checklist(data):
    grid = sheet_rows(data)
    subject = normalize_subject(grid.get(3, {}).get("B", ""))
    if not re.fullmatch(r"P\d+", subject):
        raise ValueError("请在现场清单 B3 填写被试编号，例如 P005")
    header = next(((i, {v: k for k, v in row.items()}) for i, row in grid.items()
                   if FORM_HEADERS <= set(row.values())), None)
    if header is None:
        raise ValueError("找不到现场清单表头")
    row_number, fields = header
    rows = [{"excel_row": i, **{name: values.get(col, "") for name, col in fields.items()}}
            for i, values in grid.items() if i > row_number and values.get(fields["计划序"])]
    return subject, rows


def read_label_catalog(data):
    try:
        grid = sheet_rows(data, "动作与标签")
    except ValueError as exc:
        if str(exc) == "工作簿缺少「动作与标签」工作表":
            return {}
        raise
    header = next((i for i, row in grid.items() if {"动作代码", "标签", "等级"} <= set(row.values())), None)
    if header is None:
        raise ValueError("找不到「动作与标签」表头")
    columns = {name: col for col, name in grid[header].items()}
    catalog = {}
    for i, row in grid.items():
        if i <= header:
            continue
        key = (row.get(columns["动作代码"], ""), row.get(columns["标签"], ""))
        if all(key):
            if key in catalog:
                raise ValueError(f"「动作与标签」第 {i} 行与其他行的动作码、标签重复")
            catalog[key] = row.get(columns["等级"], "")
    return catalog


def video_files(folder: Path):
    if not folder.is_dir():
        raise ValueError(f"视频目录不存在：{folder}")
    files = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
             and not p.name.startswith(".")]
    timestamped = [(p, capture_epoch(p)) for p in files]
    return sorted(timestamped, key=lambda item: (item[1] is None, item[1] or 0, item[0].name.casefold()))


def take_number(value: str) -> int:
    if re.fullmatch(r"[0-9]{1,4}", value):
        return int(value)
    return 0


def take_numbers(value: str) -> list[int]:
    """取「实拍序」一格里写的实拍序，可能不止一个（「20,21」「20、21」「20 21」）。

    一条原片同时符合多个条件时，现场会把它写进每一个符合条件的行；
    同一个条件有多条合格视频时，这一格里写上多个实拍序。
    """
    numbers: list[int] = []
    for chunk in re.split(r"[^0-9]+", value or ""):
        if chunk and int(chunk) not in numbers:
            numbers.append(int(chunk))
    return numbers


def unused_takes(text: str) -> dict[int, str]:
    """Map discarded recording numbers to the phone(s) that did not record."""
    text = re.sub(r"\s*缺\s*", "缺", text.strip().upper())
    records = {}
    for token in filter(None, re.split(r"[,，、;；\s]+", text)):
        match = re.fullmatch(r"([0-9]{1,4})(?:缺(AB|BA|A|B))?", token)
        if not match or not take_number(match[1]):
            raise ValueError(f"不采用的实拍序格式有误：{token}。可写 045、046缺B、047。")
        take, missing = take_number(match[1]), "".join(sorted(match[2] or ""))
        if take in records and records[take] != missing:
            raise ValueError(f"实拍序 {take:03d} 的缺录手机记录不一致")
        records[take] = missing
    return records


def rename_preview(data, folder_a, folder_b, front_a, side_a, *, prepare_playback=True, unused="", overrides=None):
    if front_a not in {"C0", "C180"} or side_a not in {"C90", "C270"}:
        raise ValueError("请确认主机位在两种机位组里拍的是哪个角度")
    if not folder_a or not folder_b:
        raise ValueError("请填写主机位和相对机位两台手机的原片目录")
    a, b = Path(folder_a).expanduser().resolve(), Path(folder_b).expanduser().resolve()
    if a == b:
        raise ValueError("主机位和相对机位需使用两个不同目录")
    subject, rows = read_checklist(data)
    catalog = read_label_catalog(data)
    overrides = overrides or {}
    streams = [video_files(a), video_files(b)]
    timestamps = dict(item for stream in streams for item in stream)
    by_name = [{p.name.casefold(): p for p, _ in stream} for stream in streams]
    discarded = unused_takes(unused)
    takes_by_row = [take_numbers(row["实拍序"]) for row in rows]
    counts = Counter(take for takes in takes_by_row for take in takes)
    last = max(max(counts, default=0), max(discarded, default=0))
    adopted_missing = {}
    for row, takes in zip(rows, takes_by_row):
        anchors = overrides.get(str(row["excel_row"]), {})
        values = list(anchors.values())
        if (len(takes) == 1 and counts[takes[0]] == 1
                and set(anchors) == set(CAMERA_CODE.findall(row["组别 / 机位"]))
                and len(values) == 2 and values.count(MISSING_SOURCE) == 1):
            locator = next(value for value in values if value != MISSING_SOURCE)
            phone, _, filename = locator.partition("/")
            if phone in {"A", "B"} and filename.casefold() in by_name["AB".index(phone)]:
                adopted_missing[takes[0]] = "B" if phone == "A" else "A"
    def build_timelines(missing):
        return [[take for take in range(1, last + 1) if device not in missing.get(take, "")]
                for device in "AB"]

    missing_by_take = {**adopted_missing, **discarded}
    timelines = build_timelines(missing_by_take)
    lengths_match = all(len(timeline) == len(stream) for timeline, stream in zip(timelines, streams))
    # 清单里没有任何一行采用的实拍序，就是现场废弃或试录的号。废弃片一旦从原片目录里删掉，
    # 按这些号把时间线收紧就能重新对上，不用人工在页面上填「不采用的实拍序」。
    auto_discarded: list = []
    if not lengths_match:
        gaps = [take for take in range(1, last + 1) if take not in counts]
        if gaps:
            retry = build_timelines({**missing_by_take, **{take: "AB" for take in gaps}})
            if all(len(timeline) == len(stream) for timeline, stream in zip(retry, streams)):
                timelines, lengths_match, auto_discarded = retry, True, gaps
    by_take = [dict(zip(timeline, stream)) for timeline, stream in zip(timelines, streams)]
    shared_takes = by_take[0].keys() & by_take[1].keys()
    differences = [by_take[0][take][1] - by_take[1][take][1] for take in shared_takes
                   if by_take[0][take][1] is not None and by_take[1][take][1] is not None]
    # 同一号的两条片子，拍摄时间差应该都差不多（人手上差几秒到十几秒都正常）。只要求绝大多数号
    # 的时间差落在中位数 ± PAIR_WINDOW_SECONDS 内，据此把"同一场"和"两个不相干的目录"分开。
    median_difference = sorted(differences)[len(differences) // 2] if differences else 0
    offset_spread = max(differences) - min(differences) if differences else 0
    in_window = sum(1 for value in differences
                    if abs(value - median_difference) <= PAIR_WINDOW_SECONDS)
    timed_pair = (bool(differences) and len(differences) == len(shared_takes)
                  and abs(median_difference) <= 600
                  and in_window >= max(1, int(0.9 * len(differences))))
    untimed = [[path for path, timestamp in stream if timestamp is None] for stream in streams]
    repeated_times = [len(stream) - len({timestamp for _, timestamp in stream}) for stream in streams]
    positional = lengths_match and timed_pair and not any(untimed) and not any(repeated_times)
    # 对不上时给出能照着做的原因，不只是一句"对应不明确"。
    pair_reason = ""
    if not positional:
        if not lengths_match:
            pair_reason = ("两路的条数对不上：主机位 %d 条、相对机位 %d 条，按清单应当各 %d / %d 条。"
                           "先确认两个目录都选全、没选反；某一路只有一台手机录到的号，"
                           "在「不采用的实拍序」里写「序号缺A」或「序号缺B」（两台都没录到写「序号缺AB」）。"
                           % (len(streams[0]), len(streams[1]), len(timelines[0]), len(timelines[1])))
        elif any(untimed):
            detail = "；".join(
                "%s有 %d 个：%s%s" % (PHONE_NAMES[index], len(items),
                                    "、".join(path.name for path in items[:5]),
                                    "…" if len(items) > 5 else "")
                for index, items in enumerate(untimed) if items)
            pair_reason = ("有原片读不到拍摄时间，排不了先后 —— %s。iPhone 原片自带拍摄时间；"
                           "这些片子如果是别的工具转码或导出过的，时间可能已经丢了："
                           "换回原始 .MOV 原片，或先用首页「iPhone 转码」过一遍再导入。" % detail)
        elif any(repeated_times):
            pair_reason = ("有原片的拍摄时间完全相同、分不出先后（主机位 %d 个、相对机位 %d 个重复）。"
                           "多半是这些片子被转码或导出过，拍摄时间只剩到秒。"
                           % (repeated_times[0], repeated_times[1]))
        elif not differences:
            pair_reason = "两路没有任何一号都读到拍摄时间，请确认这两个目录是同一场录的。"
        elif abs(median_difference) > 600:
            pair_reason = ("两台手机的拍摄时间差约 %.0f 分钟，不像同一场录的（或某台手机的时间被调过），"
                           "工具不敢按顺序配。" % (abs(median_difference) / 60))
        else:
            pair_reason = ("两台手机同一号的拍摄时间差忽大忽小：典型 %+.0f 秒，范围 %+.0f ~ %+.0f 秒"
                           "（只有 %d/%d 个号落在 ±%d 秒内）。先确认这两路确实是同一场、同一组人拍的；"
                           "确实是一场的，把混进来的号写进「不采用的实拍序」，或逐行用「指定原片」配。"
                           % (median_difference, min(differences), max(differences),
                              in_window, len(differences), PAIR_WINDOW_SECONDS))
    result = []
    claimants = defaultdict(list)
    for row, takes in zip(rows, takes_by_row):
        action = re.match(r"(A\d{2})\s+([^\r\n]+)", row["动作范式"])
        key = re.fullmatch(r"(A\d{2})_(E\d{2})", row["视频命名"])
        cams = set(CAMERA_CODE.findall(row["组别 / 机位"]))
        cam_a = front_a if cams == {"C0", "C180"} else side_a if cams == {"C90", "C270"} else None
        side = row["实拍侧"]
        condition = row.get("本条拍什么", "")
        natural_event = "仅记录自然发生" in condition
        entry = {
            "excel_row": row["excel_row"], "plan": row["计划序"],
            "take": takes[0] if takes else 0, "takes": takes,
            "action": row["动作范式"], "label": row["视频命名"], "condition": condition,
            "kind": row.get("动静态", ""), "orientation": row.get("横竖屏", ""),
            "severity": catalog.get(key.groups(), "") if key else "", "side": side,
            "primary_camera": "C0" if "C0" in cams else "C90",
            "natural_event": natural_event, "notes": row.get("备注", ""),
            "cameras": sorted(cams), "files": [], "issue": "", "skipped": "", "warning": "",
            "code": action[1] if action else "", "action_name": action[2] if action else "",
            "label_code": key[2] if key else "", "cam_a": cam_a,
        }
        result.append(entry)
        if row.get("状态", "已核对") != "已核对" or not row["实拍序"]:
            entry["skipped"] = ("尚未核对" if row.get("状态", "已核对") != "已核对"
                                else "仅记录自然发生，未填写实拍序" if natural_event else "未填写实拍序")
            continue
        if not takes:
            entry["issue"] = "实拍序看不清，请填数字（一条原片服务多个条件时写成 20,21）"
        elif any(number in discarded for number in takes):
            entry["issue"] = "这个实拍序同时被采用和标为不采用"
        elif not action or not key or action[1] != key[1] or cam_a is None or side not in {"无", "L", "R"}:
            entry["issue"] = "动作码、标签、侧别或机位有误"
        elif ("不分左右" in row["动作范式"]) != (side == "无"):
            entry["issue"] = "实拍侧与动作范式不符"
        elif catalog and key.groups() not in catalog:
            entry["issue"] = "动作码与标签未列在「动作与标签」"
        if entry["issue"]:
            continue
        for number in takes:
            claimants[number].append((entry, action[1], side, tuple(sorted(cams)), key[2]))
    for take, claimers in claimants.items():
        if len(claimers) < 2:
            continue
        labels = [claim[4] for claim in claimers]
        if ({claim[1] for claim in claimers} != {claimers[0][1]}
                or {claim[2] for claim in claimers} != {claimers[0][2]}
                or {claim[3] for claim in claimers} != {claimers[0][3]}
                or len(set(labels)) != len(labels)):
            for claim in claimers:
                claim[0]["issue"] = (f"实拍序 {take} 被多个条件共用，"
                                     "但动作、侧别、机位或标签有冲突，请核对清单")
    versions = defaultdict(dict)
    for entry in result:
        if entry["issue"] or entry["skipped"]:
            continue
        for number in entry["takes"]:
            versions[(entry["label"], entry["side"])].setdefault(number, None)
    for group in versions.values():
        for index, number in enumerate(sorted(group), start=1):
            group[number] = index
    for row, entry in zip(rows, result):
        if entry["issue"] or entry["skipped"]:
            continue
        anchors = dict((cam.upper(), filename.strip()) for cam, filename in re.findall(
            r"(C(?:270|180|90|0))\s*[=:：]\s*([^,，;；\r\n、]+)", entry["notes"], re.I))
        anchors.update(overrides.get(str(entry["excel_row"]), {}))
        entry["anchors"] = anchors
        cams_by_phone = (entry["cam_a"], CAMERA_PAIRS[entry["cam_a"]])
        exact_pair = all(cam in anchors for cam in cams_by_phone)
        missing = [cam for cam in cams_by_phone if anchors.get(cam) == MISSING_SOURCE]
        if missing and (not exact_pair or len(missing) != 1):
            entry["issue"] = "保留单路时，请同时指定另一路的原片"
            continue
        if len(entry["takes"]) > 1 and anchors:
            entry["issue"] = "一行采用多条原片时不能用 C0=原文件名 定位，请拆成两行或清掉备注里的定位"
            continue
        action_folder = entry["code"] + "-" + re.sub(r'[\\/:*?"<>|]', "_", entry["action_name"])
        group = versions[(entry["label"], entry["side"])]
        for take in sorted(entry["takes"]):
            sources = []
            for device, cam in enumerate(cams_by_phone):
                locator = anchors.get(cam, "")
                if locator == MISSING_SOURCE:
                    continue
                explicit_device, slash, basename = locator.partition("/")
                if slash and explicit_device.upper() in {"A", "B"}:
                    exact = by_name["AB".index(explicit_device.upper())].get(basename.casefold())
                elif exact_pair:
                    found = [d[locator.casefold()] for d in by_name if locator.casefold() in d]
                    exact = found[0] if len(found) == 1 else by_name[device].get(locator.casefold())
                else:
                    exact = by_name[device].get(locator.casefold())
                candidate = by_take[device][take][0] if positional and take in by_take[device] else None
                if cam in anchors and not exact:
                    entry["issue"] = f"{cam} 的指定原文件不存在"
                    break
                if not exact_pair and exact and candidate and exact != candidate:
                    entry["issue"] = f"{cam} 的原片定位与顺序匹配不一致"
                    break
                source = exact or candidate
                if source is None:
                    entry["issue"] = "双机对应不明确，请核对不采用序号、漏录手机或备注里的原文件名"
                    break
                if parse_stem(source.stem):
                    entry["issue"] = "源文件已是标注命名，请核对原片目录"
                    break
                sources.append((source, cam))
            if entry["issue"]:
                break
            if len(sources) == 2 and sources[0][0].parent == sources[1][0].parent:
                entry["issue"] = "两路定位到了同一台手机"
                break
            if missing:
                entry["warning"] = "；".join(filter(None, (
                    entry["warning"], f"{missing[0]} 缺录，仅保留 {sources[0][1]}")))
                entry["primary_camera"] = sources[0][1]
            version = "V%02d" % group.get(take, 1)
            parts = [subject, entry["code"], *([entry["side"]] if entry["side"] != "无" else []),
                     entry["label_code"], version]
            for source, cam in sources:
                suffix = ".mp4" if prepare_playback else source.suffix.lower()
                new_name = "_".join([*parts, cam]) + suffix
                stamp = source.stat()
                entry["files"].append({
                    "camera": cam, "original": source.name, "new": new_name,
                    "take": take, "version": version,
                    "source_phone": "A" if source.parent == a else "B",
                    "recorded_at": recorded_at(timestamps[source]),
                    "src": str(source), "folder": action_folder,
                    "size": stamp.st_size, "mtime": stamp.st_mtime_ns,
                })
    files = [f for row in result for f in row["files"]]
    names = Counter(f["new"].casefold() for f in files)
    for row in result:
        local = Counter(f["src"] for f in row["files"])
        if any(count > 1 for count in local.values()) or any(names[f["new"].casefold()] > 1 for f in row["files"]):
            row["files"] = []
            row["issue"] = "同一条原片重复使用或目标文件名重复"
    return {"subject": subject, "rows": result, "order_match": positional,
            "pair_reason": pair_reason,
            "inventory": [[{"name": path.name, "src": str(path), "recorded_at": recorded_at(stamp)}
                           for path, stamp in stream] for stream in streams],
            "discarded": discarded, "auto_discarded": auto_discarded,
            "file_counts": [len(stream) for stream in streams], "last_take": last,
            "expected_counts": [len(timeline) for timeline in timelines],
            "prepare_playback": prepare_playback}


def recorded_at(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="milliseconds") if stamp is not None else ""


DATASET_NAMED = "已处理"
DATASET_UNUSED = "未采用"
LEGACY_NAMED = "已重命名"
DATASET_LOG = "整理记录.csv"
DATASET_PROGRESS = "整理进度.json"
COMPLETION_FILE = "标注完成.json"
DATASET_CHECKLIST = "清单核对.csv"
# 旧结构留在根上的这些文件，改结构时要一起搬进被试文件夹里。
LEGACY_LOGS = ("整理记录.csv", "整理记录.xlsx", "清单核对.csv", "清单核对.xlsx", DATASET_PROGRESS)
SPACE_MARGIN = 300 * 1024 * 1024
# 成品/原片 的体积比：ultrafast + CRF 18 实测约 2.5 倍，用来估"还要腾多少地"。
OUTPUT_RATIO = 2.5
# 强杀/断电会留下这些临时目录，里面是原片的硬链接 —— 不清就等于白占一份视频的空间。
LEFTOVER_PREFIXES = (".playback-", ".试运行-", ".encode-probe-", ".~compat-src-", ".copy-")
# 「<被试编号>」这一层文件夹长这样：P021、P019…
SUBJECT_FOLDER_RE = re.compile(r"^[A-Za-z]\d+$")
_running: dict = {}
_running_lock = threading.Lock()


def _acquire_dataset(root: Path) -> None:
    """同一个数据集同时只许一个整理在跑。

    两个入口（「整理成数据集」和「继续整理」）同时干一个文件夹会互相删对方的成品，
    最坏情况是某条原片和它的成品同时消失、不可逆 —— 所以第二个直接拒绝。
    """
    key = str(Path(root).resolve())
    with _running_lock:
        if key in _running:
            raise ValueError("这个文件夹里已经有一次整理在跑了（可能是另一个页面、另一个窗口），"
                             "等它跑完或者停下来之后再试。")
        _running[key] = time.time()


def _release_dataset(root: Path) -> None:
    with _running_lock:
        _running.pop(str(Path(root).resolve()), None)


def _tree_bytes(path: Path) -> int:
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _clean_leftovers(root: Path) -> int:
    """清掉上次强杀/断电留下的临时目录：里面是原片的硬链接，不清就等于悄悄白占空间。

    现在视频分在「<被试编号>/已处理/<动作文件夹>/」，所以这些层都要扫一遍；
    旧结构（视频摊在「已重命名/」里）也留着，免得老文件夹里一直白占空间。
    """
    freed = 0
    folders = [root]
    for candidate in (root / DATASET_NAMED, root / DATASET_UNUSED, root / LEGACY_NAMED):
        if candidate.is_dir():
            folders.append(candidate)
    for named in (root / DATASET_NAMED, root / LEGACY_NAMED):
        if named.is_dir():
            folders.extend(item for item in named.iterdir() if item.is_dir())
    if root.is_dir():
        for project in root.iterdir():
            if not project.is_dir() or not SUBJECT_FOLDER_RE.fullmatch(project.name):
                continue
            folders.append(project)
            for inner in (project / DATASET_NAMED, project / DATASET_UNUSED):
                if not inner.is_dir():
                    continue
                folders.append(inner)
                folders.extend(item for item in inner.iterdir() if item.is_dir())
    for folder in folders:
        if not folder.is_dir():
            continue
        for path in list(folder.iterdir()):
            if not path.name.startswith(LEFTOVER_PREFIXES):
                continue
            size = _tree_bytes(path)
            try:
                shutil.rmtree(path) if path.is_dir() else path.unlink()
            except OSError:
                continue
            freed += size
    return freed


def _verify_playable(path: Path, source: Path | None = None) -> None:
    """转完立刻验一遍：文件在、不为空、整段能读下来，还要和原片对得上时长与音轨。

    不通过就不许删原片 —— 硬件编码器偶尔会在尾部丢帧，或者把音轨丢掉，这两种都能骗过"读一遍"。
    """
    if not path.is_file() or path.stat().st_size < 1000:
        raise RuntimeError(f"{path.name} 生成后是空的")
    result = subprocess.run(
        [get_ffmpeg(), "-v", "error", "-i", str(path), "-map", "0", "-c", "copy", "-f", "null", "-"],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise RuntimeError(f"{path.name} 转出来读不完整：{(result.stderr or result.stdout or '').strip()[-200:]}")
    if source is None:
        return
    wanted, got = compat_video.media_info(source), compat_video.media_info(path)
    if wanted["duration"] and got["duration"]:
        tolerance = max(0.5, wanted["duration"] * 0.02)
        if abs(wanted["duration"] - got["duration"]) > tolerance:
            raise RuntimeError(f"{path.name} 成品 %.1f 秒、原片 %.1f 秒，对不上（转的时候可能丢帧了）"
                               % (got["duration"], wanted["duration"]))
    if wanted["audio"] and not got["audio"]:
        raise RuntimeError(f"{path.name} 把音轨弄丢了（原片有声音）")


def _export_checked(source: Path, target: Path) -> None:
    """转码 + 整段校验。显卡那条路这次没成（驱动抽风、显存不够）就整场退回 CPU 再转一遍。"""
    try:
        export_playable(source, target)
        _verify_playable(target, source)
    except Exception:
        if not compat_video.using_hardware():
            raise
        compat_video.disable_hardware()
        target.unlink(missing_ok=True)
        export_playable(source, target)
        _verify_playable(target, source)


def _write_progress(root: Path, progress: dict) -> None:
    temp = root / (DATASET_PROGRESS + ".tmp")
    temp.write_text(json.dumps(progress, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(root / DATASET_PROGRESS)


def _dataset_bytes(folder: Path) -> int:
    """「已重命名」里真实占多少字节：同一个 inode 只算一次（多标签的硬链接不重复计）。

    exFAT / FAT32 / 网络盘没有 inode 概念（st_ino 恒为 0），那种盘上只能每个文件都算。
    """
    seen, total = set(), 0
    for path in folder.rglob("*.mp4"):
        stat = path.stat()
        if stat.st_ino == 0:
            total += stat.st_size
            continue
        if stat.st_ino not in seen:
            seen.add(stat.st_ino)
            total += stat.st_size
    return total


def dataset_progress(destination: str) -> dict:
    """给页面轮询用：现在整理到第几个了。没开始过就返回 started=False。

    进度现在写在被试文件夹里（`<数据集>/<被试编号>/整理进度.json`），旧结构直接摊在根上，
    所以两处都看，取最新的那一份。
    """
    root = Path(destination).expanduser().resolve()
    blank = {"started": False, "finished": False, "total": 0, "done": 0, "percent": 0, "current": ""}
    candidates = [root / DATASET_PROGRESS]
    if root.is_dir():
        candidates += sorted(root.glob("*/" + DATASET_PROGRESS))
    files = [item for item in candidates if item.is_file()]
    if not files:
        return blank
    path = max(files, key=lambda item: item.stat().st_mtime_ns)
    try:
        progress = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return blank
    total = len(progress.get("named", [])) + len(progress.get("unused", []))
    done = len(progress.get("done", [])) + len(progress.get("moved", []))
    finished = bool(progress.get("finished"))
    return {"started": True, "finished": finished, "total": total, "done": done,
            "percent": round(done * 100 / total) if total else 0,
            "current": "" if finished else progress.get("current", ""),
            "stats": progress.get("stats") or {}}


def _size_text(value: int) -> str:
    return "%.1f MB" % (value / 1024 ** 2) if value >= 1024 ** 2 else "%.0f KB" % (value / 1024)


def rehearsal(plan, destination: str, limit: int = 2) -> dict:
    """彩排：真转几个视频，验证这台机器能读、能转、能写、能校验出来 —— 原片一个都不动。

    临时文件建在数据集文件夹里面（同一块盘，才验得到真实的写盘与空间），转完立刻删掉。
    用途：第一次在现场跑真数据之前，用它证明"这台机器能干这活"，而不是拿 300 条原片去赌。
    """
    root = Path(destination).expanduser().resolve()
    if not destination or not root.is_dir():
        raise ValueError("请选择已存在的数据集文件夹（试运行的临时文件建在它里面，转完就删）")
    records = [record for row in plan["rows"] for record in row["files"]]
    if not records:
        raise ValueError("没有可以整理的原片：先点「预览匹配」")
    sample = []
    for phone in ("A", "B"):
        sample.extend([record for record in records if record["source_phone"] == phone][:limit])
    cleaned = _clean_leftovers(root)
    _acquire_dataset(root)
    compat_video.reset_hardware()
    try:
        return _rehearsal_locked(root, plan, sample, cleaned)
    finally:
        _release_dataset(root)


def _rehearsal_locked(root: Path, plan, sample: list, cleaned: int) -> dict:
    folder = Path(tempfile.mkdtemp(prefix=".试运行-", dir=root))
    results = []
    try:
        for record in sample:
            source = Path(record["src"])
            target = folder / record["new"]
            started = time.monotonic()
            _export_checked(source, target)
            results.append({
                "name": record["new"], "original": source.name,
                "phone": "主机位" if record["source_phone"] == "A" else "相对机位",
                "source_bytes": record["size"], "output_bytes": target.stat().st_size,
                "duration": media_duration(source),
                "seconds": round(time.monotonic() - started, 1),
            })
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    lines = ["试运行记录",
             "时间：" + time.strftime("%Y-%m-%d %H:%M:%S"),
             "清单被试：" + str(plan["subject"]),
             "编码方式：" + compat_video.encode_mode(),
             "样本（真转码，原片一个都没动）——「处理用时」是转码+校验这条片子花的时间，不是片子本身的时长："]
    for item in results:
        length = "，时长 %.1f 秒" % item["duration"] if item.get("duration") else ""
        lines.append("  %s  ←  %s  %s%s → 成品 %s，处理用时 %.1f 秒（转码 + 整段校验）"
                     % (item["name"], item["original"], _size_text(item["source_bytes"]), length,
                        _size_text(item["output_bytes"]), item["seconds"]))
    lines += ["原片：一个都没动",
              "临时文件：已删除",
              "数据集文件夹剩余空间：%.1f GB" % (shutil.disk_usage(root).free / 1024 ** 3)]
    if cleaned:
        lines.append("顺手清掉了上次中断留下的临时文件：%.1f MB" % (cleaned / 1024 ** 2))
    lines.append("结论：这台机器能读原片、能转码、能写盘、能读回 —— 可以点「整理成数据集」")
    record = root / "试运行记录.txt"
    try:
        record.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    except OSError:
        record = None
    return {"subject": plan["subject"], "samples": results,
            "encode": compat_video.encode_mode(), "cleaned_bytes": cleaned,
            "record": str(record) if record is not None else "",
            "free_bytes": shutil.disk_usage(root).free, "cleaned": not folder.exists()}


def _prepare_dataset(plan, destination: str) -> dict:
    """把预览结果整理成可执行的清单：每个原片 → 目标文件名；顺便做完所有前置校验。"""
    root = Path(destination).expanduser().resolve()
    if not destination or not root.is_dir():
        raise ValueError("请选择已存在的数据集文件夹")
    if root.parent == root:
        raise ValueError("数据集文件夹不能是磁盘根目录（%s）。换一个普通文件夹（例如 %s），"
                         "或者把「数据集文件夹」那一格留空，用默认文件夹。" % (root, root / "动作采集" / "数据集"))
    try:
        probe = root / ".write-test.tmp"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        raise ValueError("这个文件夹写不了文件（%s）：%s。多半是需要管理员权限，或者是磁盘根目录；"
                         "换一个普通文件夹（例如 %s），或者把「数据集文件夹」那一格留空，用默认文件夹。"
                         % (root, exc, root / "动作采集" / "数据集"))
    cleaned = _clean_leftovers(root)
    for name in (LEGACY_NAMED, DATASET_NAMED, DATASET_UNUSED):
        if (root / name).is_dir():
            raise ValueError(
                "这个文件夹里还是旧结构（「%s」直接摊在根上）。先点「改成新结构（把旧文件夹搬进编号里）」"
                "把它搬进去 —— 只挪位置、不动视频；或者换一个空文件夹。" % name)
    subject = str(plan.get("subject") or "").strip()
    if not subject:
        raise ValueError("清单里没有被试编号：先在《动作采集现场清单》第 3 行 B 列填上（例如 P021），再重新预览。")
    project_root = root / subject
    progress_file = project_root / DATASET_PROGRESS
    if progress_file.is_file():
        try:
            previous = json.loads(progress_file.read_text(encoding="utf-8"))
        except ValueError:
            previous = {}
        if not previous.get("finished"):
            raise ValueError("这个被试文件夹里有一次没做完的整理，先点「继续整理」把它做完，或换一个空文件夹。")
    blocked = [row for row in plan["rows"] if row["issue"]]
    if blocked:
        first = "、".join(str(row["excel_row"]) for row in blocked[:6])
        raise ValueError("还有 %d 行没配上原片（Excel 第 %s 行%s），先在预览里按红字提示处理再重新预览，"
                         "或把这些实拍序写进「不采用的实拍序」。" % (
                             len(blocked), first, "…" if len(blocked) > 6 else ""))
    records = [record for row in plan["rows"] for record in row["files"]]
    if not records:
        raise ValueError("没有可以整理的原片")
    for record in records:
        src = Path(record["src"])
        if not src.is_file():
            raise ValueError(f"原片不在了，请重新预览：{src}")
        stat = src.stat()
        if (stat.st_size, stat.st_mtime_ns) != (record["size"], record["mtime"]):
            raise ValueError(f"原片已变化，请重新预览：{src.name}")
    named_dir, unused_dir = project_root / DATASET_NAMED, project_root / DATASET_UNUSED
    taken = {path.name.casefold() for path in unused_dir.iterdir()} if unused_dir.is_dir() else set()
    used = {str(Path(record["src"]).resolve()) for record in records}
    named, metadata = [], {}
    for row in plan["rows"]:
        for record in row["files"]:
            folder = record.get("folder") or ""
            target = named_dir / folder / record["new"]
            if target.exists():
                raise ValueError(f"「{DATASET_NAMED}」里已经有 {target.name}，请换一个空文件夹，或先把旧的那份移走。")
            inside = f"{folder}/{target.name}" if folder else target.name
            named.append({"src": str(Path(record["src"]).resolve()), "name": target.name, "folder": folder,
                          "relative": f"{DATASET_NAMED}/{inside}", "take": record["take"],
                          "camera": record["camera"], "original": record["original"],
                          "phone": "主机位" if record["source_phone"] == "A" else "相对机位",
                          "row": row["excel_row"], "recorded_at": record["recorded_at"],
                          "size": record["size"]})
            metadata[target.stem.rsplit("_", 1)[0].casefold()] = {
                **{name: row[name] for name in ("excel_row", "plan", "action", "label", "condition",
                                                "kind", "orientation", "severity", "side", "primary_camera",
                                                "natural_event", "cameras", "warning")},
                "take": record["take"], "version": record["version"],
            }
    unused = []
    for index, stream in enumerate(plan["inventory"]):
        phone = ("主机位", "相对机位")[index]
        for item in stream:
            if str(Path(item["src"]).resolve()) in used:
                continue
            src = Path(item["src"])
            name = src.name if src.name.casefold() not in taken else f"{phone}_{src.name}"
            stem, suffix, count = Path(name).stem, Path(name).suffix, 2
            while name.casefold() in taken:
                name, count = f"{stem}-{count}{suffix}", count + 1
            taken.add(name.casefold())
            unused.append({"src": str(src), "name": name, "relative": f"{DATASET_UNUSED}/{name}",
                           "phone": phone})
    project_root.mkdir(parents=True, exist_ok=True)
    return {"cleaned_bytes": cleaned, "root": project_root, "subject": subject, "dataset_root": root,
            "named_dir": named_dir, "unused_dir": unused_dir, "playback": bool(plan.get("prepare_playback")),
            "progress": {"version": 1, "finished": False, "subject": plan["subject"],
                         "playback": bool(plan.get("prepare_playback")), "named": named, "unused": unused,
                         "metadata": metadata, "done": [], "moved": [],
                         "rows": [{"excel_row": row["excel_row"], "plan": row["plan"], "takes": row["takes"],
                                   "label": row["label"], "side": row["side"], "notes": row["notes"],
                                   "result": row["issue"] or row["skipped"] or row["warning"] or "已命名"}
                                  for row in plan["rows"]],
                         "discarded": {str(take): missing for take, missing in plan["discarded"].items()}}}


def _append_log(path: Path, rows: list) -> None:
    fresh = not path.exists()
    with path.open("a", encoding="utf-8", newline="") as log:
        if fresh:
            log.write("\ufeff")
        writer = csv.writer(log)
        if fresh:
            writer.writerow(["归属", "原片路径", "原文件名", "现在的位置", "实拍序", "机位",
                             "来源机位", "Excel行", "拍摄时间（UTC）"])
        writer.writerows(rows)


def _run_dataset(root: Path, named_dir: Path, unused_dir: Path, playback: bool, progress: dict) -> dict:
    """一个视频一个视频地做：转好、验过，才删这一个原片。

    这样任何时刻只多占一个视频的空间（原片直接搬走，不留副本），
    中途失败会留下「整理进度.json」，点「继续整理」接着做。
    """
    named_dir.mkdir(parents=True, exist_ok=True)
    unused_dir.mkdir(parents=True, exist_ok=True)
    done = set(progress.get("done", []))
    moved = set(progress.get("moved", []))
    saved = progress.get("stats") or {}
    stats = {"written": saved.get("written", 0), "deleted": saved.get("deleted", 0),
             "live": 0, "peak": saved.get("peak", 0)}
    todo = [item for item in progress["named"] if item["relative"] not in done]
    biggest = max((item["size"] for item in todo), default=0)
    ratio = OUTPUT_RATIO
    free = shutil.disk_usage(root).free
    if free < int(biggest * ratio) + SPACE_MARGIN:
        raise ValueError(f"磁盘剩余空间不足：转换过程中要能放下一个视频（按原片 {biggest / 1e6:.0f} MB、"
                         f"成品约 {ratio:.1f} 倍估），现在只剩 {free / 1e9:.1f} GB，先腾地方再点。")
    groups: dict = {}
    for item in progress["named"]:
        groups.setdefault(item["src"], []).append(item)
    sequence, seen = [], set()
    for item in progress["named"]:
        if item["src"] not in seen:
            seen.add(item["src"])
            sequence.append(item["src"])
    total = len(progress["named"])
    for src_key in sequence:
        pending = [item for item in groups[src_key] if item["relative"] not in done]
        if not pending:
            continue
        # 记下"正在做哪一条"，页面轮询这个文件就能显示进度条。
        _write_progress(root, {**progress, "done": sorted(done), "stats": stats,
                               "finished": False, "current": pending[0]["original"]})
        src = Path(src_key)
        try:
            if src.is_file():
                # 每做一条都看一眼剩余空间：不够就停在这条，进度已存，腾出空间点「继续整理」即可。
                left = shutil.disk_usage(root).free
                if left < int(biggest * ratio) + SPACE_MARGIN:
                    raise RuntimeError(
                        f"磁盘剩余空间不够了（只剩 {left / 1e9:.1f} GB，还要能放下一个视频并留出余量）。"
                        f"腾出空间后点「继续整理」接着做，已经做好的 {len(done)} 个不会重做。")
                primary = named_dir / pending[0].get("folder", "") / pending[0]["name"]
                primary.parent.mkdir(parents=True, exist_ok=True)
                if primary.exists():
                    primary.unlink()
                if playback:
                    _export_checked(src, primary)
                else:
                    shutil.copy2(src, primary)
                    _verify_playable(primary, src)
                size = primary.stat().st_size
                stats["written"] += size
                stats["live"] += size
                stats["peak"] = max(stats["peak"], stats["live"])
                for other in pending[1:]:
                    # 同一条原片服务多个条件：第二个名字用硬链接，不额外占空间（所以不计入写出量）。
                    other_target = named_dir / other.get("folder", "") / other["name"]
                    other_target.parent.mkdir(parents=True, exist_ok=True)
                    other_target.unlink(missing_ok=True)
                    try:
                        os.link(primary, other_target)
                    except OSError:
                        shutil.copy2(primary, other_target)
                    _verify_playable(other_target, src)
                freed = src.stat().st_size
                src.unlink()          # 到这里才删这一个原片
                stats["deleted"] += freed
                stats["live"] -= freed
                if stats["deleted"]:
                    # 拿实际做出来的成品/原片比例修正预估，别再用固定倍数去猜剩余空间。
                    ratio = max(OUTPUT_RATIO, min(4.0, stats["written"] / stats["deleted"] * 1.3))
            else:
                broken = [item["relative"] for item in pending
                          if not (named_dir / item.get("folder", "") / item["name"]).is_file()]
                if broken:
                    raise RuntimeError(f"原片不在了，{broken[0]} 也没生成")
            # 先把「这条做完了」落盘，再写记录：反过来的话，正好卡在中间被杀会重复记一行。
            done.update(item["relative"] for item in pending)
            _write_progress(root, {**progress, "done": sorted(done), "stats": stats, "finished": False})
            _append_log(root / DATASET_LOG, [
                [DATASET_NAMED, item["src"], item["original"], item["relative"], item["take"],
                 item["camera"], item["phone"], item["row"], item["recorded_at"]] for item in pending])
        except Exception as exc:
            _write_progress(root, {**progress, "done": sorted(done), "stats": stats, "finished": False})
            raise RuntimeError(
                f"整理到第 {len(done) + 1}/{total} 个（{pending[0]['original']}）失败：{exc}。"
                f"已经完成的 {len(done)} 个是好的、原片目录里剩下的没动；修好后点「继续整理」接着做。") from exc
    for item in progress["unused"]:
        if item["relative"] in moved:
            continue
        src, target = Path(item["src"]), unused_dir / item["name"]
        try:
            if src.exists():
                shutil.move(str(src), str(target))
            elif not target.exists():
                raise RuntimeError(f"这个原片找不到了：{src}")
        except OSError as exc:
            _write_progress(root, {**progress, "done": sorted(done), "moved": sorted(moved),
                                   "stats": stats, "finished": False})
            raise RuntimeError(
                f"搬「未采用」的片子时出错（{src.name}）：{exc}。原片还在原地、已经做好的不会重做，"
                f"腾出空间或关掉占用它的程序后点「继续整理」。") from exc
        moved.add(item["relative"])
        _write_progress(root, {**progress, "done": sorted(done), "moved": sorted(moved),
                               "stats": stats, "finished": False})
        _append_log(root / DATASET_LOG, [[DATASET_UNUSED, item["src"], item["name"],
                                          item["relative"], "", "", item["phone"], "", ""]])
    (named_dir / BATCH_MANIFEST).write_text(
        json.dumps({"version": 1, "takes": progress["metadata"]}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    with (root / DATASET_CHECKLIST).open("w", encoding="utf-8-sig", newline="") as log:
        writer = csv.writer(log)
        writer.writerow(["Excel行", "计划序", "实拍序", "动作标签", "实拍侧", "结果", "备注"])
        for row in progress["rows"]:
            writer.writerow([row["excel_row"], row["plan"],
                             ",".join(str(take) for take in row["takes"]), row["label"], row["side"],
                             row["result"], row["notes"]])
        for take, missing in sorted(progress["discarded"].items(), key=lambda pair: int(pair[0])):
            writer.writerow(["", "", take, "", "", "不采用", f"缺{missing}" if missing else ""])
    _write_progress(root, {**progress, "done": sorted(done), "moved": sorted(moved),
                           "stats": {**stats, "written": _dataset_bytes(named_dir)}, "finished": True})
    written = _dataset_bytes(named_dir)
    return {"root": root, "named": named_dir, "unused": unused_dir, "log": root / DATASET_LOG,
            "named_count": len(progress["named"]), "unused_count": len(progress["unused"]),
            "written_bytes": written, "peak_extra_bytes": stats["peak"],
            "net_bytes": written - stats["deleted"]}


def organize_dataset(plan, destination: str) -> dict:
    """就地整理成数据集：采用的视频转成 mp4 放进「<被试编号>/已处理/<动作文件夹>/」，
    其余原片原样搬进「<被试编号>/未采用/」。

    原片是搬走、不是复制，所以不需要再准备一份空间；哪个视频转好验过，就立刻删哪个原片。
    """
    prepared = _prepare_dataset(plan, destination)
    _acquire_dataset(prepared["root"])
    compat_video.reset_hardware()      # 每次整理重新试一次显卡：上一次抽风不该拖累这一场
    try:
        _write_progress(prepared["root"], prepared["progress"])
        result = _run_dataset(prepared["root"], prepared["named_dir"], prepared["unused_dir"],
                              prepared["playback"], prepared["progress"])
    finally:
        _release_dataset(prepared["root"])
    return {**result, "cleaned_bytes": prepared["cleaned_bytes"], "subject": prepared["subject"]}


def _find_unfinished_progress(root: Path) -> tuple:
    """找这次要接着做的进度文件：新的在「<被试编号>/整理进度.json」，旧的直接摊在根上。"""
    candidates = [root / DATASET_PROGRESS]
    if root.is_dir():
        candidates += sorted(root.glob("*/" + DATASET_PROGRESS))
    found = False
    for path in candidates:
        if not path.is_file():
            continue
        found = True
        try:
            progress = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError("「%s/%s」读不出来（%s）：先把它删掉或者换一个文件夹。"
                             % (path.parent.name, path.name, exc)) from exc
        if not progress.get("finished"):
            return path.parent, progress
    if found:
        raise ValueError("这次的整理已经做完了")
    raise ValueError("这个文件夹里没有没做完的整理")


def resume_dataset(destination: str) -> dict:
    """继续上一次没做完的整理（进度记在「整理进度.json」里，新结构在被试文件夹里）。"""
    root = Path(destination).expanduser().resolve()
    project_root, progress = _find_unfinished_progress(root)
    legacy = project_root == root          # 旧结构：视频摊在根上的「已重命名/」里
    cleaned = _clean_leftovers(root)
    _acquire_dataset(project_root)
    compat_video.reset_hardware()
    try:
        named_dir = project_root / (LEGACY_NAMED if legacy else DATASET_NAMED)
        result = _run_dataset(project_root, named_dir, project_root / DATASET_UNUSED,
                              bool(progress.get("playback", True)), progress)
    finally:
        _release_dataset(project_root)
    return {**result, "cleaned_bytes": cleaned}


def _subject_from_videos(folder) -> str:
    """从已改名的视频文件名里读被试编号（六段式第一段，例如 P021）。"""
    counts: dict = {}
    if folder is not None and Path(folder).is_dir():
        for path in Path(folder).rglob("*"):
            if not path.is_file() or path.suffix.lower() not in {".mp4", ".mov", ".m4v"}:
                continue
            head = path.stem.split("_", 1)[0]
            if re.fullmatch(r"[A-Za-z]\d+", head):
                key = head.upper()
                counts[key] = counts.get(key, 0) + 1
    if not counts:
        return ""
    return max(counts.items(), key=lambda pair: pair[1])[0]


def _subject_from_manifest(folder) -> str:
    """从「标注批次.json」的 key（p021_a13_l_e00_v01）里读被试编号。"""
    if folder is None:
        return ""
    try:
        data = json.loads((Path(folder) / BATCH_MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    for key in (data.get("takes") or {}):
        match = re.match(r"([A-Za-z]\d+)_", str(key))
        if match:
            return match.group(1).upper()
    return ""


TAKE_IN_NAME_RE = re.compile(r"[A-Za-z]\d+_([A-Za-z]\d+)_")


def _load_manifest(*folders: Path) -> dict:
    for folder in folders:
        path = Path(folder) / BATCH_MANIFEST
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                return {}
    return {}


def _action_folder_name(manifest: dict, name: str) -> str:
    """这条视频该放进哪个动作文件夹：先查标注批次.json，查不到就用文件名里的动作码。"""
    entry = (manifest.get("takes") or {}).get(Path(name).stem.rsplit("_", 1)[0].casefold()) or {}
    match = re.match(r"(A\d{2})\s+([^\r\n]+)", str(entry.get("action") or ""))
    if match:
        return match.group(1) + "-" + re.sub(r'[\\/:*?"<>|]', "_", match.group(2).strip())
    code = TAKE_IN_NAME_RE.match(name)
    return code.group(1) if code else ""


def _csv_action_folder(name: str) -> str:
    """P021-A14-双脚提踵_labels.csv → A14-双脚提踵。"""
    match = re.match(r"[A-Za-z]\d+-(.+)_labels\.csv$", name, re.IGNORECASE)
    return match.group(1) if match else ""


def _split_completion(source: Path, target_dir: Path, project_root: Path,
                      manifest: dict, subs: dict, moves: list) -> bool:
    """把摊在「已处理」根上的标注完成.json 按动作拆进各自的动作文件夹。

    返回 True 表示每个动作都写了一份新的（拆分前的原件会被挪到编号层留底）。
    """
    try:
        records = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    buckets: dict = {}
    for key, record in records.items():
        name = str(record.get("source") or "")
        folder = _action_folder_name(manifest, name) if name else ""
        buckets.setdefault(folder, {})[key] = record
    fresh = True
    for folder, bucket in buckets.items():
        target_folder = target_dir / folder if folder else target_dir
        target = target_folder / COMPLETION_FILE
        if target.exists():
            fresh = False
            continue
        subs[str(target)] = json.dumps(bucket, ensure_ascii=False, indent=2)
        moves.append(("split", source, target))
    if fresh:
        backup = project_root / "标注完成-拆分前.json"
        if not backup.exists():
            moves.append(("move", source, backup))
    return fresh


def _split_labels_csv(source: Path, target_dir: Path, project_root: Path, manifest: dict,
                      subject: str, subs: dict, moves: list) -> bool:
    """摊平状态下标过的 CSV（名字会是「P021-已处理_labels.csv」）按动作拆进动作文件夹。

    只涉及一个动作时直接改好名字搬过去；涉及多个动作时按动作各写一份。
    返回 True 表示已经处理（原文不留在「已处理」根上）。
    """
    try:
        with source.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
    except (OSError, ValueError):
        return False
    if len(rows) < 2:
        return False
    header, body = rows[0], rows[1:]
    column = header.index("来源视频") if "来源视频" in header else None
    buckets: dict = {}
    for row in body:
        name = row[column] if column is not None and column < len(row) else ""
        folder = _action_folder_name(manifest, str(name)) if name else ""
        buckets.setdefault(folder, []).append(row)
    if not buckets:
        return False
    if len(buckets) == 1 and list(buckets)[0]:
        folder = list(buckets)[0]
        target = target_dir / folder / ("%s-%s_labels.csv" % (subject, folder))
        if target.exists():
            return False
        moves.append(("move", source, target))
        return True
    fresh = True
    for folder, bucket in buckets.items():
        target_folder = target_dir / folder if folder else target_dir
        target = target_folder / ("%s-%s_labels.csv" % (subject, folder or DATASET_NAMED))
        if target.exists():
            fresh = False
            continue
        import io
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(header)
        writer.writerows(bucket)
        subs[str(target)] = "\ufeff" + buffer.getvalue()
        moves.append(("write", source, target))
    if fresh:
        backup = project_root / ("拆分前-" + source.name)
        if not backup.exists():
            moves.append(("move", source, backup))
    return fresh


def migrate_layout(destination: str, apply: bool = False) -> dict:
    """把目录就地摆成「<被试编号>/{未采用, 已处理/<动作>/视频}」。

    两种情况都认：
    ① 旧结构 —— 根上直接是「已重命名」「未采用」（老版本整理出来的）；
    ② 半新结构 —— 「<编号>/已处理」里视频还摊平着（没按动作分文件夹）。
    只挪位置、改文件夹名，视频一个字节都不动。apply=False 只列清单（干跑）。
    """
    root = Path(destination).expanduser().resolve()
    if not destination or not root.is_dir():
        raise ValueError("请选择已存在的数据集文件夹")

    named_root = root / LEGACY_NAMED if (root / LEGACY_NAMED).is_dir() else (
        root / DATASET_NAMED if (root / DATASET_NAMED).is_dir() else None)
    unused_root = root / DATASET_UNUSED if (root / DATASET_UNUSED).is_dir() else None
    subject_dir = next((path for path in sorted(root.iterdir())
                        if path.is_dir() and SUBJECT_FOLDER_RE.match(path.name)), None)
    project_root = None
    if named_root is None and unused_root is None:
        if subject_dir is None:
            raise ValueError("这个文件夹里没有可以整理的结构（没看到「%s」「%s」，也没有「P021」这种编号文件夹）。"
                             % (LEGACY_NAMED, DATASET_UNUSED))
        # 填的是上一层：视频在「<被试编号>/」里面（新结构，或者编号层里还是旧结构）
        named = next((folder for folder in (subject_dir / DATASET_NAMED, subject_dir / LEGACY_NAMED)
                      if folder.is_dir()), None)
        unused = subject_dir / DATASET_UNUSED if (subject_dir / DATASET_UNUSED).is_dir() else None
        project_root = subject_dir
    elif named_root is not None and named_root.name == DATASET_NAMED and subject_dir is None:
        # 填的就是被试那一层：里面直接是「已处理」「未采用」
        named, unused, project_root = named_root, unused_root, root
    else:
        # 旧结构：根上摊着「已重命名」「未采用」，要补一层编号（编号算出来再定）
        named, unused = named_root, unused_root

    for candidate in [root / DATASET_PROGRESS, *sorted(root.glob("*/" + DATASET_PROGRESS))]:
        if not candidate.is_file():
            continue
        try:
            unfinished = not json.loads(candidate.read_text(encoding="utf-8")).get("finished")
        except ValueError:
            unfinished = False
        if unfinished:
            raise ValueError("这批还有没做完的整理（%s 里写着没完成）：先点「继续上次没做完的整理」把它做完，"
                             "再整理结构。" % candidate.relative_to(root))

    subject = (_subject_from_videos(named) or _subject_from_manifest(named)
               or (_subject_from_videos(subject_dir) if subject_dir else "")
               or (subject_dir.name if subject_dir is not None else ""))
    if not subject:
        raise ValueError("看不出这批视频的被试编号（文件名不像 P021_A13_… 这种）：先确认这批是不是已经用工具"
                         "改过名；也可以手动新建一个「P021」文件夹、把「已重命名」「未采用」挪进去。")
    if project_root is None:
        project_root = root / subject
    target_named, target_unused = project_root / DATASET_NAMED, project_root / DATASET_UNUSED
    manifest = _load_manifest(named, target_named, project_root)
    moves: list = []
    subs: dict = {}
    in_place = named is not None and named.resolve() == target_named.resolve()

    def place(source: Path, target_dir: Path) -> None:
        """视频/CSV 放进对应动作文件夹；已经是文件夹的整个搬过去。"""
        if source.is_dir():
            moves.append(("move", source, target_dir / source.name))
            return
        if source.name == BATCH_MANIFEST and in_place:
            return                                    # 它就该待在「已处理」根上
        if source.name == COMPLETION_FILE:
            if in_place:
                _split_completion(source, target_dir, project_root, manifest, subs, moves)
                return
            moves.append(("move", source, target_dir / source.name))
            return
        if source.suffix.lower() == ".csv":
            folder = _csv_action_folder(source.name)
            existing = {path.name for path in target_dir.iterdir() if path.is_dir()} if target_dir.is_dir() else set()
            if in_place and (not folder or folder not in existing):
                # 摊平状态下标出来的 CSV：名字里写的是「已处理」而不是动作名 → 按内容拆
                if _split_labels_csv(source, target_dir, project_root, manifest, subject, subs, moves):
                    return
            moves.append(("move", source, target_dir / folder / source.name if folder
                          else target_dir / source.name))
            return
        folder = _action_folder_name(manifest, source.name)
        moves.append(("move", source, target_dir / folder / source.name if folder
                      else target_dir / source.name))

    if named is not None:
        for path in sorted(named.iterdir()):
            if in_place:
                if path.is_dir():
                    continue                              # 已经分好的动作文件夹，不用动
                if path.name in LEGACY_LOGS and path.name != BATCH_MANIFEST:
                    moves.append(("move", path, project_root / path.name))
                    continue
                if path.name == BATCH_MANIFEST:
                    continue
            place(path, target_named)
    if unused is not None and unused.resolve() != target_unused.resolve():
        for path in sorted(unused.iterdir()):
            moves.append(("move", path, target_unused / path.name))
    if project_root != root:
        for name in LEGACY_LOGS:
            path = root / name
            if path.is_file():
                moves.append(("move", path, project_root / name))
    moves = [item for item in moves if Path(item[1]).resolve() != Path(item[2]).resolve()]
    conflicts = [dst for _, _, dst in moves if dst.exists() and str(dst) not in subs]
    summary = {
        "root": str(root), "subject": subject, "project_root": str(project_root),
        "named": str(target_named), "unused": str(target_unused), "apply": bool(apply),
        "count": len(moves), "bytes": sum(_tree_bytes(src) for _, src, _ in moves),
        "conflicts": [str(item) for item in conflicts[:10]],
        "plan": ["%s → %s" % (src.relative_to(root), dst.relative_to(root)) for _, src, dst in moves[:15]],
    }
    if conflicts:
        raise ValueError("目标位置已经有同名的东西（%s…）：先把它移走或者改名，再重新整理。"
                         % "、".join(item.name for item in conflicts[:3]))
    if not apply or not moves:
        return summary
    target_named.mkdir(parents=True, exist_ok=True)
    moved = 0
    for kind, src, dst in moves:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if kind in {"split", "write"}:
            if not src.is_file():
                continue
            dst.write_text(subs[str(dst)], encoding="utf-8")
        else:
            shutil.move(str(src), str(dst))
            if not dst.exists():
                raise RuntimeError("搬「%s」没成功（目标 %s 没出现）：已经搬好的不动，再看一眼报错，"
                                   "或者手动把剩下的挪过去。" % (src.name, dst))
        moved += 1
    if named is not None and named.resolve() != target_named.resolve() \
            and named.is_dir() and not any(named.iterdir()):
        named.rmdir()
    if unused is not None and unused.resolve() != target_unused.resolve() \
            and unused.is_dir() and not any(unused.iterdir()):
        unused.rmdir()
    summary["moved"] = moved
    return summary
