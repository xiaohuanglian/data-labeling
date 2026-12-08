# -*- coding: utf-8 -*-
"""把 iPhone 的 HEVC/.mov 转成 H.264 MP4。

用的是项目已有的 imageio-ffmpeg，不另装编码器。
转换结果统一写成同名 .mp4，主文件名不变；原文件挪到同目录的 iphone原片。
已经是 H.264 MP4 的文件跳过。H.264 的 .mov 只换封装，不重编码。
HEVC 会重编码。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".avi", ".mkv", ".webm"}
SKIP_DIRS = {"iphone原片", "作废", "处理后视频"}
HEVC_CODECS = {"hevc", "h265", "hev1", "hvc1", "dvhe", "dvh1"}
H264_CODECS = {"h264", "avc", "avc1"}


def _ffmpeg_candidates() -> list[Path]:
    """按「最可能是我们自己包里那份」的顺序，列出所有该找的地方。

    便携包里 ffmpeg 在 runtime/Lib/site-packages/imageio_ffmpeg/binaries/ 下。
    Windows 上 imageio 自己的探测偶尔会找不到（解压工具改名、路径带中文、权限），
    所以这里自己再找一遍，找到就用，不必依赖它的探测结果。
    """
    here = Path(__file__).resolve().parent
    roots = [Path(sys.executable).resolve().parent, here, here.parent]
    found: list[Path] = []
    for root in roots:
        found.extend([root / "ffmpeg.exe", root / "ffmpeg"])
    for root in roots:
        for folder in (
            root / "Lib" / "site-packages" / "imageio_ffmpeg" / "binaries",
            root / "site-packages" / "imageio_ffmpeg" / "binaries",
            root / "imageio_ffmpeg" / "binaries",
        ):
            if folder.is_dir():
                found.extend(sorted(path for path in folder.glob("ffmpeg-*") if path.is_file()))
    return found


def get_ffmpeg() -> str:
    override = os.environ.get("IMAGEIO_FFMPEG_EXE")
    if override and Path(override).is_file():
        return override
    for candidate in _ffmpeg_candidates():
        if candidate.is_file():
            return str(candidate)
    try:
        import imageio_ffmpeg
    except ImportError as exc:
        raise RuntimeError(
            "缺少 imageio-ffmpeg，请先执行：pip install -r requirements.txt"
        ) from exc
    try:
        return imageio_ffmpeg.get_ffmpeg_exe()
    except RuntimeError as exc:
        raise RuntimeError(
            "找不到可用的 ffmpeg（转码、读拍摄时间都要用它）。便携包请先完整解压到本地磁盘，"
            "再双击「诊断.cmd」，把生成的 诊断报告.txt 发回给开发。"
        ) from exc


def media_duration(path: Path) -> float | None:
    """读这条视频本身的时长（秒）。读不到返回 None —— 只用来给现场显示「这条片子多长」。"""
    try:
        result = subprocess.run([get_ffmpeg(), "-hide_banner", "-i", str(path)],
                                check=False, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    text = (result.stderr or "") + (result.stdout or "")
    match = re.search(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", text)
    if match is None:
        return None
    hours, minutes, seconds = match.groups()
    return round(int(hours) * 3600 + int(minutes) * 60 + float(seconds), 1)


def media_info(path: Path) -> dict:
    """时长（秒，不取整）+ 有没有音轨 —— 用来核对成品和原片是不是一路货。

    只看「能不能整段读下来」不够：硬件编码器偶尔会在尾部丢帧、或者 remux 把音轨丢掉，
    这两种都能通过 `-f null` 那种读一遍的检查，所以要拿时长和音轨比一比。
    """
    info = {"duration": None, "audio": False}
    try:
        result = subprocess.run([get_ffmpeg(), "-hide_banner", "-i", str(path)],
                                check=False, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return info
    text = (result.stderr or "") + (result.stdout or "")
    match = re.search(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", text)
    if match:
        hours, minutes, seconds = match.groups()
        info["duration"] = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    info["audio"] = bool(re.search(r"Stream #\d+:\d+.*?: Audio:", text))
    return info


def pick_folder() -> str:
    from pick_path import pick_folder as choose

    return choose("选择 iPhone 视频所在文件夹")


def _unlink_quietly(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def video_codec(path: Path) -> str:
    src, source_link = _ascii_source(path)
    try:
        result = subprocess.run(
            [get_ffmpeg(), "-hide_banner", "-i", src.name],
            cwd=src.parent,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    finally:
        _unlink_quietly(source_link)
    text = (result.stderr or "") + (result.stdout or "")
    for line in text.splitlines():
        if "Video:" not in line:
            continue
        part = line.split("Video:", 1)[1].strip()
        token = part.split()[0] if part else ""
        return token.lower().strip(",")
    return ""


def plan_action(codec: str, suffix: str) -> str:
    """返回 skip、remux 或 transcode。"""
    codec = (codec or "").lower()
    suffix = suffix.lower()
    if codec in HEVC_CODECS or codec == "prores":
        return "transcode"
    if codec in H264_CODECS and suffix == ".mp4":
        return "skip"
    if codec in H264_CODECS and suffix in {".mov", ".m4v", ".qt"}:
        return "remux"
    if suffix in {".mov", ".m4v", ".qt"}:
        return "transcode"
    return "skip"


def iter_videos(root: Path):
    if root.is_file():
        if root.suffix.lower() in VIDEO_EXTS and not root.name.startswith("."):
            yield root
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in SKIP_DIRS and not name.startswith(".")
        ]
        for name in filenames:
            if name.startswith("."):
                continue
            path = Path(dirpath) / name
            if path.suffix.lower() in VIDEO_EXTS:
                yield path


def scan_folder(folder: str) -> list[dict]:
    from pick_path import clean_user_path

    root = Path(clean_user_path(folder)).expanduser()
    if not root.exists():
        raise FileNotFoundError(f"找不到文件夹：{folder}")
    items = []
    for path in iter_videos(root):
        codec = video_codec(path)
        action = plan_action(codec, path.suffix)
        items.append(
            {
                "path": str(path),
                "name": path.name,
                "codec": codec or "未知",
                "action": action,
            }
        )
    return items


def _run_ffmpeg(args: list[str], cwd: Path) -> None:
    result = subprocess.run(args, cwd=cwd, check=False, capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "ffmpeg 失败").strip()
        raise RuntimeError(err[-800:])


def _remux(src: Path, dst: Path, timestamp_args: list[str], *, browser_audio=False) -> None:
    codecs = ["-c:v", "copy", "-c:a", "aac", "-b:a", "160k"] if browser_audio else ["-c", "copy"]
    _run_ffmpeg(
        [
            get_ffmpeg(),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            src.name,
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            # 保留拍摄时间等原始元数据：排顺序要靠它，丢了就排不回来了。
            "-map_metadata",
            "0",
            *timestamp_args,
            *codecs,
            "-movflags",
            "+faststart+use_metadata_tags",
            "-f",
            "mp4",
            dst.name,
        ],
        src.parent,
    )


# 现场一批几百条视频，速度优先：preset 取 ultrafast。
# 本机实测（同一段 6 秒 4K HEVC 样片）：veryfast 4.7 秒 → ultrafast 2.0 秒（快 2.4 倍），
# 代价是同样 CRF 下体积约 2.5 倍（现场已确认"视频变大无所谓"）。
# 想要更小的文件就把这里改回 "veryfast"（慢一倍多）或 "medium"（更慢更小）。
X264_PRESET = "ultrafast"
X264_CRF = "18"

# 显卡编码：能用的机器上比 CPU 快好几倍。只做"试得通就用"——探测一次，
# 之后任何一步出问题就整场退回 CPU，绝不因为显卡抽风把活干坏（每条成品还要整段校验过才删原片）。
#
# 参数一律走「按画质」而不是「按码率」：这批片子要拿去训模型，不能为了省体积把画质压下去。
# 本机实测（4 秒 4K 10bit HEVC 样片；SSIM 越高越接近原片，体积是相对原片的百分比）：
#   CPU libx264 CRF 18        SSIM 0.9986   224%
#   显卡 固定码率 45M           SSIM 0.9958   104%   ← 比 CPU 档差，所以不用
#   显卡 按画质（≈下面配的档）   SSIM 0.9982   165%
HARDWARE_CANDIDATES = {
    # 顺序 = 优先试哪个：N 卡 → Intel → A 卡 → Windows 自带；第三项 True = 按画质（False = 只有码率模式）
    "win32": [
        ("h264_nvenc", ["-rc", "vbr", "-cq", "19", "-preset", "p5", "-tune", "hq"], True),
        ("h264_qsv", ["-global_quality", "18", "-preset", "medium"], True),
        ("h264_amf", ["-rc", "cqp", "-qp_i", "20", "-qp_p", "22", "-qp_b", "24",
                      "-quality", "quality"], True),
        ("h264_mf", [], False),   # Windows 自带的这个只有码率模式（最后兜底用）
    ],
    "darwin": [("h264_videotoolbox", ["-allow_sw", "0", "-q:v", "80"], True)],
}.get(sys.platform, [])
HARDWARE_BITRATE_FACTOR = 1.4        # 只给码率模式的编码器用：H.264 效率低于 HEVC，给 1.4 倍余量
HARDWARE_MIN_BITRATE = 20_000_000
HARDWARE_MAX_BITRATE = 45_000_000    # 别把成品撑得比原片大太多（现场磁盘有限）
HARDWARE_DECODE_ARGS = {
    # 解码也交给显卡：iPhone 原片是 4K 10bit HEVC，软解往往才是真正的瓶颈。
    # 本机实测（4 秒 4K 10bit HEVC 样片）：显卡编码 + 软解 4.9 秒、显卡编码 + 显卡解码 2.7 秒；
    # CPU 越慢的机器这个差距越大。
    "win32": ["-hwaccel", "auto"],
    "darwin": ["-hwaccel", "videotoolbox"],
}.get(sys.platform, [])
_hardware = {"probed": False, "encoder": "", "params": [], "quality": True, "decode": False}


def _probe_decode() -> bool:
    """这台机器能不能用显卡解 iPhone 那种 10bit HEVC。

    解码器名字在 ffmpeg 里存在 ≠ 这台机器能解：缺驱动、老显卡不支持 main10 都会栽。
    所以真造一段 1 秒的 10bit HEVC 出来、真解一遍，解不动就老实退回软解。
    """
    if not HARDWARE_DECODE_ARGS:
        return False
    folder = Path(tempfile.mkdtemp(prefix=".decode-probe-"))
    sample = folder / "probe.mov"
    try:
        _run_ffmpeg(
            [get_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30", "-t", "1",
             "-pix_fmt", "yuv420p10le", "-c:v", "libx265", "-preset", "ultrafast",
             "-crf", "24", "-tag:v", "hvc1", "-f", "mov", sample.name],
            folder,
        )
        if not sample.is_file() or sample.stat().st_size < 1000:
            return False
        _run_ffmpeg(
            [get_ffmpeg(), "-hide_banner", "-loglevel", "error",
             *HARDWARE_DECODE_ARGS, "-i", sample.name, "-f", "null", "-"],
            folder,
        )
    except RuntimeError:
        return False
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return True


def _target_bitrate(source: Path) -> str:
    seconds = media_duration(source)
    if not seconds:
        return "%dM" % (HARDWARE_MIN_BITRATE // 1_000_000)
    bits = source.stat().st_size * 8 / seconds
    wanted = min(max(bits * HARDWARE_BITRATE_FACTOR, HARDWARE_MIN_BITRATE), HARDWARE_MAX_BITRATE)
    return "%dM" % max(2, round(wanted / 1_000_000))


def _hardware_codec(name: str, extra: list[str], quality: bool,
                    source: Path | None = None) -> list[str]:
    """拼显卡编码参数：按画质的编码器不传码率，只有码率模式的才按源码率算一个目标码率。"""
    args = [name, *extra]
    if not quality:
        args += ["-b:v", _target_bitrate(source) if source is not None else "3M"]
    return args


def _probe_hardware() -> tuple[str, list[str]]:
    """试一次「这台机器能不能真出片子」，结果记下来整场复用。

    编码器名字在 ffmpeg 里存在 ≠ 这台机器能用：缺驱动、显卡被占、编码器不支持真写 mp4，
    都可能在正式转码时才炸。所以按正式那套参数（真 mp4、high profile、avc1、aac、faststart）
    真编一小段，再整段读回来，两关都过才用它。
    """
    if _hardware["probed"]:
        return _hardware["encoder"], list(_hardware["params"])
    _hardware["probed"] = True
    _hardware["decode"] = _probe_decode()
    for name, extra, quality in HARDWARE_CANDIDATES:
        folder = Path(tempfile.mkdtemp(prefix=".encode-probe-"))
        sample = folder / "probe.mp4"
        try:
            _run_ffmpeg(
                [get_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30",
                 "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                 "-t", "1", "-shortest",
                 "-map", "0:v:0", "-map", "1:a:0",
                 "-c:v", *_hardware_codec(name, extra, quality),
                 "-pix_fmt", "yuv420p", "-profile:v", "high", "-tag:v", "avc1",
                 "-c:a", "aac", "-b:a", "160k",
                 "-movflags", "+faststart+use_metadata_tags", "-f", "mp4", sample.name],
                folder,
            )
            if not sample.is_file() or sample.stat().st_size < 1000:
                continue
            _run_ffmpeg(
                [get_ffmpeg(), "-v", "error", "-i", sample.name,
                 "-map", "0", "-c", "copy", "-f", "null", "-"],
                folder,
            )
        except RuntimeError:
            continue
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        _hardware["encoder"], _hardware["params"] = name, list(extra)
        _hardware["quality"] = quality
        return name, list(extra)
    return "", []


def using_hardware() -> bool:
    return bool(_hardware["encoder"])


def disable_hardware() -> None:
    """这次没成：整场退回 CPU，不再试。"""
    _hardware.update(probed=True, encoder="", params=[], quality=True, decode=False)


def reset_hardware() -> None:
    _hardware.update(probed=False, encoder="", params=[], quality=True, decode=False)


def encode_mode() -> str:
    """给页面/记录用的一行说明：这一场实际用哪条路编码、哪条路解码。"""
    name = _hardware["encoder"]
    decode = "显卡解码" if _hardware["decode"] else "CPU 解码"
    if name:
        return "显卡编码（%s）+ %s" % (name, decode)
    if not HARDWARE_CANDIDATES and not HARDWARE_DECODE_ARGS:
        return "CPU 编码（libx264 %s）" % X264_PRESET
    return "CPU 编码（libx264 %s）+ %s（这台机器没有可用的显卡编码）" % (X264_PRESET, decode)


def _transcode_args(src: Path, dst: Path, timestamp_args: list[str],
                    codec: list[str], hw_decode: bool = False) -> list[str]:
    return [
        get_ffmpeg(),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        *(HARDWARE_DECODE_ARGS if hw_decode else []),
        "-i",
        src.name,
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        # 保留拍摄时间等原始元数据：排顺序要靠它，丢了就排不回来了。
        "-map_metadata",
        "0",
        *timestamp_args,
        "-c:v",
        *codec,
        "-pix_fmt",
        "yuv420p",
        "-profile:v",
        "high",
        "-tag:v",
        "avc1",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-movflags",
        "+faststart+use_metadata_tags",
        "-f",
        "mp4",
        dst.name,
    ]


def _transcode(src: Path, dst: Path, timestamp_args: list[str]) -> None:
    # 默认会按拍摄方向把画面转正，Windows 播放器不用再认旋转标记。
    name, extra = _probe_hardware()
    if name:
        attempts = [True, False] if _hardware["decode"] else [False]
        for use_decode in attempts:
            try:
                _run_ffmpeg(
                    _transcode_args(src, dst, timestamp_args,
                                    _hardware_codec(name, extra, _hardware["quality"], src),
                                    hw_decode=use_decode),
                    src.parent,
                )
                return
            except RuntimeError:
                # 这条没跑起来：先去掉显卡解码再试一次，再不行就整场退回 CPU。
                # 半成品一律清掉，不让它污染结果。
                _unlink_quietly(dst)
                if use_decode:
                    _hardware["decode"] = False
                    continue
                disable_hardware()
    use_decode = bool(_hardware["decode"]) and not name
    _run_ffmpeg(
        _transcode_args(src, dst, timestamp_args,
                        ["libx264", "-preset", X264_PRESET, "-crf", X264_CRF],
                        hw_decode=use_decode),
        src.parent,
    )


def _ascii_temp(path: Path, suffix: str) -> Path:
    """同目录下的临时文件名只含 ASCII，避免 Windows 上的中文路径问题。"""
    return path.parent / f".~compat-{uuid.uuid4().hex}{suffix}"


def _ascii_source(path: Path) -> tuple[Path, Path | None]:
    """给 ffmpeg 一个 ASCII 入口；优先硬链接，失败就退回原路径。"""
    if str(path).isascii():
        return path, None
    link = path.parent / f".~compat-src-{uuid.uuid4().hex}{path.suffix.lower()}"
    try:
        os.link(path, link)
        return link, link
    except OSError:
        return path, None


def convert_file(file_path: str) -> dict:
    from capture_time import capture_epoch

    path = Path(file_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"找不到文件：{file_path}")
    codec = video_codec(path)
    action = plan_action(codec, path.suffix)
    if action == "skip":
        return {"ok": True, "action": "skip", "name": path.name, "codec": codec}

    # 主文件名不变，扩展名统一成 .mp4。
    desired = path.with_suffix(".mp4")
    if desired != path and desired.exists():
        try:
            same_file = desired.samefile(path)
        except OSError:
            same_file = desired.resolve() == path.resolve()
        if not same_file:
            raise FileExistsError(f"已有 {desired.name}，没有覆盖")

    tmp = _ascii_temp(path, ".mp4")
    recorded = capture_epoch(path)
    timestamp_args = []
    if recorded is not None:
        utc_time = datetime.fromtimestamp(recorded, tz=timezone.utc)
        timestamp_args = ["-metadata", "creation_time=" + utc_time.isoformat()]
    src, source_link = _ascii_source(path)
    try:
        if action == "remux":
            try:
                _remux(src, tmp, timestamp_args)
            except RuntimeError:
                action = "transcode"
                if tmp.exists():
                    tmp.unlink()
                _transcode(src, tmp, timestamp_args)
        else:
            _transcode(src, tmp, timestamp_args)
        if not tmp.is_file() or tmp.stat().st_size < 1000:
            raise RuntimeError("转换结果是空的")
        archive = path.parent / "iphone原片"
        archive.mkdir(exist_ok=True)
        archived = archive / path.name
        if archived.exists():
            archived = archive / f"{path.stem}-{path.stat().st_mtime_ns}{path.suffix}"
        path.replace(archived)
        try:
            tmp.replace(desired)
        except Exception:
            archived.replace(path)
            raise
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    finally:
        _unlink_quietly(source_link)
    return {
        "ok": True,
        "action": action,
        "name": path.name,
        "output": desired.name,
        "archived": str(archived),
        "codec": codec,
    }


def export_playable(source: Path, destination: Path) -> None:
    """Write an H.264 MP4 for browser playback, leaving the source untouched."""
    from capture_time import capture_epoch

    codec = video_codec(source)
    if codec in H264_CODECS and source.suffix.lower() == ".mp4":
        # 直写最终名的话，中途被打断会留下一个"看着完整"的半成品 —— 先写临时名再原子替换。
        staged = destination.with_name(".copy-" + destination.name)
        shutil.copy2(source, staged)
        staged.replace(destination)
        return
    timestamp = capture_epoch(source)
    metadata = [] if timestamp is None else [
        "-metadata", "creation_time=" + datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
    ]
    with tempfile.TemporaryDirectory(prefix=".playback-", dir=destination.parent) as folder:
        work = Path(folder)
        staged = work / ("source" + source.suffix.lower())
        output = work / "video.mp4"
        try:
            os.link(source, staged)
        except OSError:
            shutil.copy2(source, staged)
        if codec in H264_CODECS:
            try:
                _remux(staged, output, metadata, browser_audio=True)
            except RuntimeError:
                _transcode(staged, output, metadata)
        else:
            _transcode(staged, output, metadata)
        output.replace(destination)
