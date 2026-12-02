# -*- coding: utf-8 -*-
"""Windows 现场自检：读拍摄时间 / 排序改名 / 撤销 / 转码。

现场同事正式干活前，双击便携包根目录的 `自检.cmd` 跑这个脚本。脚本会在系统
临时目录下建一个中文名的独立目录，用 ffmpeg 造 3 个带真实 creation_time 的
假 iPhone 原片，把「读拍摄时间 → 排序改名 → 撤销 → 转码」这条链路真跑一遍，
每一步打印 ✅ / ❌。

- 全部通过：打印「自检通过 6/6」，退出码 0。
- 任何一步失败：写清这意味着什么、该怎么办，退出码 1。
- 临时目录无论成功还是失败都会删掉，不在用户目录里留任何东西。

开发机上直接跑：``python3 windows_selfcheck.py``
便携包里由 `自检.cmd` 调用：``runtime\\python.exe -X utf8 app\\selfcheck.py``
（在便携包里本文件位于 app/，和 compat_video.py 同级；在仓库里位于仓库根。）
"""

from __future__ import annotations

import os
import platform
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 不在 app 目录里留 __pycache__，保持现场目录干净。
sys.dont_write_bytecode = True


def _force_utf8() -> None:
    """Windows 控制台里保证中文和 ✅ 不会因为编码崩掉。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


_force_utf8()

# 本文件无论放在仓库根（开发机）还是便携包的 app\ 目录下，都要能找到同级的模块。
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:
    import compat_video
    import capture_time
    import iphone_import
except Exception as _exc:  # noqa: BLE001 - 现场要的是一句人话，不是 traceback
    print("❌ 自检脚本导入工具自身的模块失败：%s: %s" % (type(_exc).__name__, _exc))
    print("   这意味着：compat_video.py / capture_time.py / iphone_import.py 不在脚本旁边，")
    print("             或者 imageio-ffmpeg 等依赖缺失，工具本身就跑不起来。")
    print("   该怎么办：确认便携包完整解压（app\\ 和 runtime\\ 都在），本脚本放在 app\\selfcheck.py；")
    print("             开发机上请在仓库根目录运行。先别在这台机器上干活。")
    sys.exit(1)

OK = "✅"
NO = "❌"
TOTAL = 6

# ---- 测试用例的固定设定 -------------------------------------------------
# 三个假原片的拍摄时刻（UTC），间隔 30 秒；文件名顺序和拍摄顺序故意不一致。
BASE_UTC = datetime(2026, 3, 5, 8, 15, 30, tzinfo=timezone.utc)
# 模拟国内手机：Apple 字段写本地时间 +08:00，creation_time 写同一时刻的 UTC。
CAMERA_TZ = timezone(timedelta(hours=8))
CASES = (
    ("SVMU9911.MOV", 0),        # 拍得最早
    ("视频-乱码测试.MOV", 30),   # 文件名带中文
    ("SVMU1122.MOV", 60),       # 拍得最晚
)
SUBDIR_NAME = "原片-中文目录"
ARCHIVE_NAME = "iphone原片"
TRANSCODE_NAME = "视频-乱码测试.MOV"
NEW_NAME_RE = re.compile(r"^A001_(\d{8})_C(\d{3})\.MOV$")

CTX: dict = {}


class CheckFailed(Exception):
    def __init__(self, what: str, meaning: str, action: str) -> None:
        super().__init__(what)
        self.what = what
        self.meaning = meaning
        self.action = action


def fail(what: str, meaning: str, action: str):
    raise CheckFailed(what, meaning, action)


def good(message: str) -> None:
    print(OK + " " + message)


def _tail(text: str | None, limit: int = 600) -> str:
    text = (text or "").strip()
    if not text:
        return "（没有输出）"
    return text if len(text) <= limit else "…" + text[-limit:]


def _run(args: list, cwd: Path | None = None, timeout: int = 300):
    try:
        return subprocess.run(
            args,
            cwd=None if cwd is None else str(cwd),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        fail(
            "命令超时（超过 %d 秒没结束）：%s" % (timeout, args[0]),
            "这台机器上 ffmpeg 卡住了，现场批量处理时会一直没反应。",
            "先看任务管理器里有没有卡死的 ffmpeg.exe；重启电脑再跑一次自检，仍超时就把输出发给开发。",
        )
    except OSError as exc:
        fail(
            "命令起不来：%s（%s）" % (args[0], exc),
            "ffmpeg 二进制本身缺了或者被安全软件拦了，读时间、转码都会失败。",
            "确认便携包完整解压、杀毒软件没把 runtime 里的 ffmpeg 删掉，然后重新解压一份完整包。",
        )


# ---- 各项检查 -----------------------------------------------------------


def _ffmpeg_bin_dir() -> Path | None:
    """包里 ffmpeg 应该待的目录（拿不到就返回 None）。"""
    try:
        from imageio_ffmpeg._utils import _get_bin_dir

        return Path(_get_bin_dir())
    except Exception:  # noqa: BLE001
        return None


def _ffmpeg_advice() -> str:
    return (
        "在资源管理器里打开 runtime\\Lib\\site-packages\\imageio_ffmpeg\\binaries："
        "里面没有 ffmpeg-*.exe（或大小不是 100 MB 左右）就是没解压全，用 7-Zip 重新解压整包；"
        "文件在的话，右键它 → 属性 → 勾「解除锁定」，再把便携包整个目录加进 Windows 安全中心的排除项，"
        "然后重跑自检。开发机上执行 pip install -r requirements.txt。"
    )


def _ffmpeg_diagnosis() -> list:
    """ffmpeg 找不到时，逐条查清到底是「文件不在」还是「文件在但被拦住」。"""
    lines = []
    folder = _ffmpeg_bin_dir()
    if folder is None:
        lines.append("查不到 imageio_ffmpeg 的 binaries 目录：这个包的依赖没装全。")
        return lines
    lines.append("包里放 ffmpeg 的目录：%s" % folder)
    if not folder.is_dir():
        lines.append("这个目录不存在 → 解压不完整，或者被安全软件删掉了。")
        return lines
    found = sorted(item for item in folder.glob("ffmpeg-*") if item.is_file())
    if not found:
        lines.append("这个目录里没有任何 ffmpeg-* 文件 → 解压不完整，或者被安全软件删掉了。")
        return lines
    for item in found:
        try:
            size = item.stat().st_size
        except OSError:
            size = -1
        lines.append("找到文件：%s（%.1f MB）" % (item.name, size / 1024 / 1024))
    exe = found[0]
    try:
        proc = subprocess.run(
            [str(exe), "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except Exception as exc:  # noqa: BLE001
        lines.append("直接运行它失败：%s" % exc)
        lines.append("→ 文件在，但 Windows 不让它跑：多半是杀毒软件拦了，或者没解除锁定。")
        return lines
    text = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0 or not text:
        lines.append("直接运行它退出码 %s：%s" % (proc.returncode, _tail(text, 300)))
        lines.append("→ 文件在，但跑不起来：多半被安全软件拦了，或解压时被截断。")
        return lines
    lines.append("直接运行它可以：%s" % text.splitlines()[0].strip())
    lines.append("→ 能跑却找不到，把这个文件的完整路径填进环境变量 IMAGEIO_FFMPEG_EXE 再启动工具。")
    return lines


def check_env() -> None:
    version = sys.version.split()[0]
    print("   Python：%s" % version)
    print("   解释器：%s" % sys.executable)
    print("   系统：%s %s (%s)" % (platform.system(), platform.release(), platform.machine()))
    if sys.version_info < (3, 8):
        fail(
            "Python 版本太老：%s" % version,
            "工具里的代码需要 Python 3.8 以上，老版本会直接报语法错。",
            "用便携包自带的 runtime\\python.exe（3.13）；开发机上确认用的是 python3。",
        )

    try:
        ffmpeg = compat_video.get_ffmpeg()
    except Exception as exc:  # noqa: BLE001
        for line in _ffmpeg_diagnosis():
            print("   " + line)
        fail(
            "找不到 ffmpeg：%s" % exc,
            "读创作时间、造测试片、转码全靠这个二进制，缺了整条链路都不能用。",
            _ffmpeg_advice(),
        )
    print("   ffmpeg：%s" % ffmpeg)
    proc = _run([ffmpeg, "-version"], timeout=60)
    text = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0 or not text:
        fail(
            "ffmpeg 跑不起来（退出码 %s）：%s" % (proc.returncode, _tail(text, 300)),
            "ffmpeg 存在但启动就失败，说明这个二进制和这台电脑不匹配（或者被杀毒软件拦住）。",
            "重新解压一份完整便携包；64 位 Windows 10/11 才支持，32 位系统或非常老的系统换一台电脑。",
        )
    first_line = text.splitlines()[0].strip()
    print("   版本：%s" % first_line)
    CTX["ffmpeg"] = ffmpeg
    good("Python %s 与 ffmpeg 都能正常启动" % version)


def check_make() -> None:
    work = CTX["work"]
    folder = CTX["folder"]
    folder.mkdir()
    ffmpeg = CTX["ffmpeg"]

    alpha = sorted(name for name, _ in CASES)
    shot = [name for name, _ in sorted(CASES, key=lambda case: case[1])]
    if alpha == shot:
        fail(
            "自检用例本身写错了：文件名字母序和拍摄顺序一样",
            "这样测不出「按拍摄时间排序」是不是真的生效。",
            "这是自检脚本的问题，请把这段发给开发。",
        )
    print("   字母序：%s" % "、".join(alpha))
    print("   拍摄序：%s" % "、".join(shot))

    for index, (name, offset) in enumerate(CASES, 1):
        moment = BASE_UTC + timedelta(seconds=offset)
        # 先写成 ASCII 临时名：Windows 上 ffmpeg 处理中文文件名不保险，
        # 造完再用 Python 改回目标名（改名的能力本来就是现场要用的）。
        staged = folder / ("gen-%d.mov" % index)
        args = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=64x64:rate=6",
            "-t",
            "1",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            # mvhd 里的 UTC 时间
            "-metadata",
            "creation_time=" + moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
            # iPhone 自己写的本地拍摄时间（优先读这个）
            "-metadata",
            "com.apple.quicktime.creationdate="
            + moment.astimezone(CAMERA_TZ).strftime("%Y-%m-%dT%H:%M:%S%z"),
            "-movflags",
            "+use_metadata_tags",
            "-f",
            "mov",
            staged.name,
        ]
        proc = _run(args, cwd=folder, timeout=180)
        if proc.returncode != 0 or not staged.is_file():
            fail(
                "用 ffmpeg 造测试原片失败（%s）：%s" % (name, _tail(proc.stderr)),
                "这台机器上的 ffmpeg 不能编码 h264，正式的转码环节同样会失败。",
                "把这段报错整段发给开发；先别用这台机器批量转码。",
            )
        staged.rename(folder / name)
        print("   %s  %d 字节  （拍摄时间 %s）"
              % (name, (folder / name).stat().st_size,
                 moment.astimezone(CAMERA_TZ).strftime("%Y-%m-%d %H:%M:%S")))

    if not SUBDIR_NAME.isascii():
        print("   测试目录名含中文：%s" % SUBDIR_NAME)
    good("3 个假原片已生成（中文目录 + 中文文件名，拍摄时间间隔 30 秒）")


def _naming_tz(source: str):
    """改名时用的时区：Apple 字段是本地时间（+08:00），creation_time 是 UTC。"""
    return CAMERA_TZ if source.startswith("com.apple") else timezone.utc


def _expected_stamp(offset: int, source: str) -> str:
    """按「实际读到的字段」推算改名时应该写进文件名的时间戳。"""
    moment = BASE_UTC + timedelta(seconds=offset)
    local = moment.astimezone(_naming_tz(source))
    return local.strftime("%H%M%S") + "%02d" % (local.microsecond // 10000)


def check_read_time() -> None:
    folder = CTX["folder"]
    epochs: dict = {}
    expected_new: dict = {}
    for index, (name, offset) in enumerate(sorted(CASES, key=lambda case: case[1]), 1):
        path = folder / name
        want = (BASE_UTC + timedelta(seconds=offset)).timestamp()
        epoch = capture_time.capture_epoch(path)
        if epoch is None:
            fail(
                "读不出 %s 的拍摄时间（capture_epoch 返回 None）" % name,
                "这个视频会被当成「读不到时间」扔到整批的最后，顺序就错了。",
                "把文件发给开发；如果只是个别文件，用 iPhone 或 ffmpeg 重新导出一次再试。",
            )
        if abs(epoch - want) > 1.0:
            fail(
                "%s 读到的拍摄时间和实际差了 %.0f 秒" % (name, epoch - want),
                "时间读歪了，排序会把顺序排错，改出来的 _C### 号就是错的。",
                "把文件发给开发核对；先别用这台机器排序改名。",
            )
        info = iphone_import.probe_created(path)
        if info is None:
            fail(
                "ffmpeg 看不到 %s 的拍摄时间元数据" % name,
                "改名那一步靠 ffmpeg 读到的 creation_time 排序；这里认不出来，文件会被排到最后（99999999）。",
                "确认便携包里的 ffmpeg 是原装的（没被替换或删过），重新解压一份完整包再试。",
            )
        if abs(info[0] - want) > 1.0:
            fail(
                "ffmpeg 读到的 %s 拍摄时间和实际差了 %.0f 秒" % (name, info[0] - want),
                "两条读时间的路径结果不一致，排序会不准。",
                "把这份输出整段发给开发。",
            )
        epochs[name] = epoch
        expected_new[name] = "A001_%s_C%03d%s" % (
            _expected_stamp(offset, info[2]),
            index,
            Path(name).suffix,
        )
        tz = _naming_tz(info[2])
        print("   %s → %s（%s，来自 %s）"
              % (name,
                 datetime.fromtimestamp(epoch, tz).strftime("%Y-%m-%d %H:%M:%S"),
                 "+08:00" if tz is CAMERA_TZ else "UTC",
                 info[2]))

    order = sorted(epochs, key=lambda name: epochs[name])
    want_order = [name for name, _ in sorted(CASES, key=lambda case: case[1])]
    if order != want_order:
        fail(
            "读到的时间先后顺序不对：实际 %s" % "、".join(order),
            "整批视频会被排成错的顺序，_C### 序号全乱。",
            "把这份输出整段发给开发，先别排序改名。",
        )
    CTX["epochs"] = epochs
    CTX["expected_new"] = expected_new
    good("3 个原片的拍摄时间都读对了，先后顺序与设定一致（间隔 30 秒）")


def check_rename() -> None:
    work = CTX["work"]
    folder = CTX["folder"]
    expected_new = CTX["expected_new"]

    result = iphone_import.plan(str(work))
    items = result.get("items") or []
    if len(items) != 3:
        fail(
            "plan() 只认出 %d 个视频（应该是 3 个）" % len(items),
            "检测视频这一步漏文件了，现场会漏改名。",
            "把这份输出整段发给开发；确认测试目录里确实只有这 3 个视频。",
        )
    if result.get("unknown"):
        fail(
            "有 %d 个文件读不到拍摄时间，会被排到最后" % result["unknown"],
            "这些文件的名字会被写成 99999999，顺序只能靠人工核对。",
            "把这份输出整段发给开发。",
        )
    got = {item["old"]: item["new"] for item in items}
    if got != expected_new:
        fail(
            "plan() 算出的新名字不对：实际 %s，应该 %s"
            % (got, expected_new),
            "排序改名规则没按预期工作，改出来的名字和顺序都可能不对。",
            "把这份输出整段发给开发，先别改名。",
        )
    for item in items:
        print("   %s → %s（%s，来自 %s）"
              % (item["old"], item["new"], item["when"] or "读不到时间", item["source"] or "-"))

    applied = iphone_import.apply(str(work))
    if applied.get("renamed") != 3:
        fail(
            "apply() 只改了 %s 个文件（应该是 3 个）" % applied.get("renamed"),
            "改名没全做完，文件夹会处于改名改一半的状态。",
            "把 `_导入记录` 里的记录和这份输出一起发给开发；用「撤销上一次」退回原状。",
        )
    for old, new in expected_new.items():
        if not (folder / new).is_file():
            fail("改名后找不到 %s" % new, "改名没有真正落盘。", "把这份输出整段发给开发。")
        if (folder / old).exists():
            fail("改名后原文件 %s 还在" % old, "文件被复制了而不是改名，会出现重复素材。",
                 "把这份输出整段发给开发。")

    rows = []
    for new in expected_new.values():
        match = NEW_NAME_RE.match(new)
        if not match:
            fail(
                "改出来的名字不符合 A001_HHMMSSCC_C###.MOV 规则：%s" % new,
                "工具后续页面按这个名字排序，规则不符顺序就乱了。",
                "把这份输出整段发给开发。",
            )
        stamp = match.group(1)
        if not (int(stamp[0:2]) < 24 and int(stamp[2:4]) < 60 and int(stamp[4:6]) < 60):
            fail(
                "改出来的名字里时间戳不像时刻：%s" % new,
                "时间格式不对，页面读名字排序会读错。",
                "把这份输出整段发给开发。",
            )
        rows.append((int(match.group(2)), capture_time.capture_epoch(folder / new), new))
    rows.sort()
    if [row[0] for row in rows] != [1, 2, 3]:
        fail("_C### 序号不是 001/002/003：%s" % [row[2] for row in rows],
             "序号没按顺序生成。", "把这份输出整段发给开发。")
    if rows[0][1] is None or rows[1][1] is None or rows[2][1] is None \
            or not (rows[0][1] < rows[1][1] < rows[2][1]):
        fail(
            "_C### 序号顺序和拍摄时间顺序对不上：%s" % [(row[2], row[1]) for row in rows],
            "序号是排序页和标注页排序的依据，这里错后面全错。",
            "把这份输出整段发给开发，先别用这批素材干活。",
        )
    CTX["renamed"] = expected_new
    good("3 个文件已按拍摄顺序改成 A001_HHMMSSCC_C###.MOV，序号和时间顺序一致")


def check_undo() -> None:
    work = CTX["work"]
    folder = CTX["folder"]
    renamed = CTX["renamed"]

    result = iphone_import.undo(str(work))
    if result.get("restored") != 3 or result.get("skipped"):
        fail(
            "undo() 只退回了 %s 个文件，跳过 %s 个"
            % (result.get("restored"), result.get("skipped")),
            "撤销没把文件全退回去，文件夹里会剩下改过名的文件，后续分不清哪次是哪次。",
            "把这份输出整段发给开发；剩下的文件按 `_导入记录` 里的对照手动改回来。",
        )
    for old, new in renamed.items():
        if (folder / new).exists():
            fail("撤销后 %s 还在" % new, "文件没有真正退回原名，会出现重复。",
                 "把这份输出整段发给开发。")
        if not (folder / old).is_file():
            fail("撤销后找不到原文件名 %s" % old, "撤销没退干净。",
                 "把这份输出整段发给开发；`_导入记录` 里有对照。")
        print("   %s → %s" % (new, old))
    listing = sorted(path.name for path in folder.iterdir())
    print("   撤销后目录内容：%s" % "、".join(listing))
    good("3 个文件全部退回了原文件名，和改名前一致")


def check_transcode() -> None:
    folder = CTX["folder"]
    src = folder / TRANSCODE_NAME
    if not src.is_file():
        fail("找不到要转码的测试文件：%s" % TRANSCODE_NAME,
             "上一步撤销没退回原文件名。", "把这份输出整段发给开发。")
    before = capture_time.capture_epoch(src)
    if before is None:
        fail("转码前读不到 %s 的拍摄时间" % TRANSCODE_NAME,
             "原片本身没有可读的拍摄时间，转码后更保不住。", "把这份输出整段发给开发。")

    try:
        result = compat_video.convert_file(str(src))
    except Exception as exc:  # noqa: BLE001
        fail(
            "转码失败（%s）：%s" % (type(exc).__name__, _tail(str(exc), 400)),
            "这台机器上 ffmpeg 转不了视频，现场素材变不成 Windows 能播的 mp4。",
            "把这段报错整段发给开发；先别在这台机器上批量转码，原片先留着别删。",
        )
    action = result.get("action")
    print("   动作：%s（codec=%s）" % (action, result.get("codec")))

    out = src.with_suffix(".mp4")
    if not out.is_file() or out.stat().st_size < 1000:
        fail(
            "转码没有产出可用的 mp4：%s" % out.name,
            "输出文件不存在或者是空文件，播放器和标注页都打不开。",
            "把这份输出整段发给开发；先别删原片。",
        )
    codec = compat_video.video_codec(out)
    if not codec:
        fail(
            "转码产出的 %s 连 ffmpeg 都读不出来" % out.name,
            "mp4 可能没写完或者已经损坏，现场打开会报错。",
            "把这份输出整段发给开发；换一台电脑再试。",
        )
    if codec not in compat_video.H264_CODECS:
        fail(
            "转码产出的编码是 %s，不是 Windows 通用的 h264" % codec,
            "现场电脑可能播不了，后续标注页也会出问题。",
            "把这份输出整段发给开发。",
        )
    after = capture_time.capture_epoch(out)
    if after is None:
        fail(
            "转码后的 %s 读不到拍摄时间" % out.name,
            "拍摄时间丢了，以后重新导入时这个文件会被排到最后，顺序找不回来。",
            "把这份输出整段发给开发；原片已经进 iphone原片/，先别删。",
        )
    if abs(after - before) > 1.0:
        fail(
            "转码前后拍摄时间不一致（转码前 %s，转码后 %s）"
            % (datetime.fromtimestamp(before, CAMERA_TZ).strftime("%Y-%m-%d %H:%M:%S"),
               datetime.fromtimestamp(after, CAMERA_TZ).strftime("%Y-%m-%d %H:%M:%S")),
            "转码把拍摄时间改了，这批视频以后重排顺序会错。",
            "把这份输出整段发给开发；先别批量转码。",
        )
    archived = folder / ARCHIVE_NAME / TRANSCODE_NAME
    if not archived.is_file():
        fail(
            "原片没有被挪进 %s/ 目录（找不到 %s）" % (ARCHIVE_NAME, archived),
            "原片可能被删了或者还在原地，现场分不清哪是原片哪是成品。",
            "把这份输出整段发给开发；先别删任何文件。",
        )
    if src.exists():
        fail(
            "原片还在原位：%s" % src.name,
            "同一段素材会有两份，标注时容易选错。",
            "把这份输出整段发给开发。",
        )
    print("   输出：%s（%d 字节，h264）" % (out.name, out.stat().st_size))
    print("   原片：%s" % Path(result.get("archived") or archived))
    print("   拍摄时间：转码前 %s == 转码后 %s"
          % (datetime.fromtimestamp(before, CAMERA_TZ).strftime("%Y-%m-%d %H:%M:%S"),
             datetime.fromtimestamp(after, CAMERA_TZ).strftime("%Y-%m-%d %H:%M:%S")))
    good("转码这条链路正常：出 h264 的 mp4，拍摄时间没变，原片进了 %s/" % ARCHIVE_NAME)


CHECKS = (
    ("环境：Python 与 ffmpeg", check_env),
    ("造原片：3 个带真实拍摄时间的假 MOV", check_make),
    ("读拍摄时间：capture_epoch 读得对、排得对", check_read_time),
    ("按序改名：plan / apply 出 A001_HHMMSSCC_C###.MOV", check_rename),
    ("撤销：undo 全部退回原文件名", check_undo),
    ("转码：convert_file 出 mp4 且保住拍摄时间", check_transcode),
)


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        try:
            os.chmod(path, 0o700)
            path.unlink()
        except OSError:
            pass


def _rmdir(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        try:
            os.chmod(path, 0o700)
            path.rmdir()
        except OSError:
            pass


def _rmtree(path: Path) -> bool:
    """删干净临时目录（Windows 上只读文件先改权限再删），返回是否删净。"""
    if not path.exists():
        return True
    for dirpath, dirnames, filenames in os.walk(path, topdown=False):
        for name in filenames:
            _unlink(Path(dirpath) / name)
        for name in dirnames:
            _rmdir(Path(dirpath) / name)
    _rmdir(path)
    return not path.exists()


def _show_failure(exc: CheckFailed) -> None:
    print(NO + " " + exc.what)
    print("   这意味着：" + exc.meaning)
    print("   该怎么办：" + exc.action)


def main() -> int:
    print("=" * 62)
    print(" Windows 现场自检：读拍摄时间 / 排序改名 / 撤销 / 转码")
    print("=" * 62)

    try:
        work = Path(tempfile.mkdtemp(prefix="现场自检-")).resolve()
    except OSError as exc:
        print(NO + " 建不了临时工作目录：%s" % exc)
        print("   这意味着：脚本没地方造测试文件，自检做不了。")
        print("   该怎么办：看系统盘（通常是 C:）还有没有空间、当前账户能不能写临时目录；"
              "仍不行就把这句话发给开发。")
        return 1
    CTX["work"] = work
    CTX["folder"] = work / SUBDIR_NAME
    print("   自检工作目录：%s" % work)

    failed_at = 0
    try:
        for index, (title, func) in enumerate(CHECKS, 1):
            print("\n[%d/%d] %s" % (index, TOTAL, title))
            try:
                func()
            except CheckFailed as exc:
                _show_failure(exc)
                failed_at = index
                break
            except Exception as exc:  # noqa: BLE001
                _show_failure(
                    CheckFailed(
                        "自检脚本自己出错了：%s: %s" % (type(exc).__name__, exc),
                        "不是工具本身一定有问题，是自检脚本遇到了没预料到的异常。",
                        "把上面这段输出整段发给开发，先别在这台机器上干活。",
                    )
                )
                failed_at = index
                break
        passed = TOTAL if not failed_at else failed_at - 1
    finally:
        removed = _rmtree(work)

    print()
    if failed_at:
        print(NO + " 自检未通过：%d/%d 项通过，第 %d 项失败" % (passed, TOTAL, failed_at))
    else:
        print(OK + " 自检通过 %d/%d" % (TOTAL, TOTAL))
    if removed:
        print(OK + " 临时目录已清理：%s" % work)
    else:
        print(NO + " 临时目录没能删干净，请手动删掉：%s" % work)

    if failed_at or not removed:
        print("→ 这台机器先别开工，把上面的输出整段发给开发。")
        return 1
    print("→ 读时间 / 排序改名 / 撤销 / 转码这条链路在这台机器上是好的，可以开始干活。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
