"""Read the field checklist and prepare a non-destructive naming batch."""
from __future__ import annotations

import csv
import io
import json
import posixpath
import re
import shutil
import tempfile
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

from capture_time import capture_epoch
from compat_video import export_playable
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


DATASET_NAMED = "已重命名"
DATASET_UNUSED = "未采用"
DATASET_LOG = "整理记录.csv"


def organize_dataset(plan, destination: str) -> dict:
    """就地整理成数据集：采用的原片改名后放进「已重命名」，其余原片原样搬进「未采用」。

    先把新文件全部生成并校验通过，最后一步才删原片 —— 中途失败不会丢东西。
    """
    root = Path(destination).expanduser().resolve()
    if not destination or not root.is_dir():
        raise ValueError("请选择已存在的数据集文件夹")
    records = [record for row in plan["rows"] for record in row["files"]]
    if not records:
        raise ValueError("没有可以整理的原片")
    for record in records:
        src = Path(record["src"])
        stat = src.stat()
        if (stat.st_size, stat.st_mtime_ns) != (record["size"], record["mtime"]):
            raise ValueError(f"原片已变化，请重新预览：{src.name}")
    used = {str(Path(record["src"]).resolve()) for record in records}
    unused = [(("主机位", "相对机位")[index], Path(item["src"]))
              for index, stream in enumerate(plan["inventory"]) for item in stream
              if str(Path(item["src"]).resolve()) not in used]
    named_dir, unused_dir = root / DATASET_NAMED, root / DATASET_UNUSED
    named_dir.mkdir(exist_ok=True)
    unused_dir.mkdir(exist_ok=True)
    planned = [(record, named_dir / record["new"]) for record in records]
    for _, target in planned:
        if target.exists():
            raise ValueError(f"「{DATASET_NAMED}」里已经有 {target.name}，请换一个空文件夹，或先把旧的那份移走。")
    taken = {path.name.casefold() for path in unused_dir.iterdir()}
    moves = []
    for phone, src in unused:
        name = src.name if src.name.casefold() not in taken else f"{phone}_{src.name}"
        stem, suffix, index = Path(name).stem, Path(name).suffix, 2
        while name.casefold() in taken:
            name, index = f"{stem}-{index}{suffix}", index + 1
        taken.add(name.casefold())
        moves.append((phone, src, unused_dir / name))
    written = []
    try:
        for record, target in planned:
            if plan.get("prepare_playback"):
                try:
                    export_playable(Path(record["src"]), target)
                except (OSError, RuntimeError) as exc:
                    raise RuntimeError(f"实拍序 {record['take']:03d} 的 {record['original']} 转换失败：{exc}") from exc
            else:
                shutil.copy2(record["src"], target)
            if not target.is_file() or not target.stat().st_size:
                raise RuntimeError(f"生成的 {target.name} 是空文件，已中止")
            written.append(target)
    except Exception:
        for target in written:
            target.unlink(missing_ok=True)
        raise
    for record, _ in planned:
        src = Path(record["src"])
        if src.exists():
            src.unlink()
    for _, src, target in moves:
        shutil.move(str(src), str(target))
    metadata = {}
    for row in plan["rows"]:
        for record in row["files"]:
            metadata[(named_dir / record["new"]).stem.rsplit("_", 1)[0].casefold()] = {
                **{name: row[name] for name in ("excel_row", "plan", "action", "label", "condition",
                                                "kind", "orientation", "severity", "side", "primary_camera",
                                                "natural_event", "cameras", "warning")},
                "take": record["take"], "version": record["version"],
            }
    (named_dir / BATCH_MANIFEST).write_text(
        json.dumps({"version": 1, "takes": metadata}, ensure_ascii=False, indent=2), encoding="utf-8")
    with (root / DATASET_LOG).open("w", encoding="utf-8-sig", newline="") as log:
        writer = csv.writer(log)
        writer.writerow(["归属", "原片路径", "原文件名", "现在的位置", "实拍序", "机位",
                         "来源机位", "Excel行", "拍摄时间（UTC）"])
        for row in plan["rows"]:
            for record in row["files"]:
                writer.writerow([DATASET_NAMED, record["src"], record["original"],
                                 str((named_dir / record["new"]).relative_to(root)), record["take"],
                                 record["camera"], "主机位" if record["source_phone"] == "A" else "相对机位",
                                 row["excel_row"], record["recorded_at"]])
        for phone, src, target in moves:
            writer.writerow([DATASET_UNUSED, str(src), src.name,
                             str(target.relative_to(root)), "", "", phone, "", ""])
    with (root / "清单核对.csv").open("w", encoding="utf-8-sig", newline="") as log:
        writer = csv.writer(log)
        writer.writerow(["Excel行", "计划序", "实拍序", "动作标签", "实拍侧", "结果", "备注"])
        for row in plan["rows"]:
            writer.writerow([row["excel_row"], row["plan"],
                             ",".join(str(take) for take in row["takes"]), row["label"], row["side"],
                             row["issue"] or row["skipped"] or row["warning"] or "已命名", row["notes"]])
        for take, missing in sorted(plan["discarded"].items()):
            writer.writerow(["", "", take, "", "", "不采用", f"缺{missing}" if missing else ""])
    return {"root": root, "named": named_dir, "unused": unused_dir, "log": root / DATASET_LOG,
            "named_count": len(planned), "unused_count": len(moves)}
