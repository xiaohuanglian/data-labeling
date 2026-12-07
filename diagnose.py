"""现场诊断：一次查清「便携包缺了什么 / ffmpeg 为什么用不了 / 这台机器能不能跑」。

放在便携包根目录（和 双击开始.cmd 同一层），双击 诊断.cmd。
只读检查，不改动任何文件；报告由脚本自己写到同目录的 诊断报告.txt
（UTF-8 带 BOM，记事本直接能看），不依赖 cmd 的重定向。
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import importlib
import importlib.metadata
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

FF_NAME = "ffmpeg-win-x86_64-v9.0.2.exe"
FF_REL = Path("runtime/Lib/site-packages/imageio_ffmpeg/binaries")
FF_WANT_SIZE = 105_423_872
FF_WANT_SHA = "MlYXPz-L_9ffEiJ8aK32gCXtsYMic6lTBoinux7Y7ew"
PACKAGE_FILES = (
    "runtime/python.exe",
    "app/app.py",
    "app/selfcheck.py",
    "双击开始.cmd",
    "自检.cmd",
    "动作采集现场清单.xlsx",
    "使用说明.txt",
)
LIBS = ("flask", "cv2", "numpy", "PIL", "imageio_ffmpeg")
# 安装包名和模块名不一样的那几个：查版本要用前者
DIST_NAMES = {"cv2": "opencv-python", "PIL": "pillow", "imageio_ffmpeg": "imageio-ffmpeg"}

problems: list[str] = []
notes: list[str] = []


def head(title: str) -> None:
    print()
    print("-" * 62)
    print(title)
    print("-" * 62)


def say(text: str) -> None:
    print("  " + text)


def ok(text: str) -> None:
    print("  [OK] " + text)


def problem(text: str) -> None:
    problems.append(text)
    print("  [!!] " + text)


def note(text: str) -> None:
    notes.append(text)
    print("  ·  " + text)


class _Tee:
    """同时往屏幕和报告文件写；屏幕编码不了就跳过，不能让诊断本身崩掉。"""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, text: str) -> int:
        for stream in self.streams:
            try:
                stream.write(text)
            except (UnicodeEncodeError, OSError):
                pass
        return len(text)

    def flush(self) -> None:
        for stream in self.streams:
            try:
                stream.flush()
            except OSError:
                pass


def check_candidates(root: Path) -> None:
    head("[3] 工具会按顺序找这些位置（找到第一个能用的就用它）")
    try:
        sys.path.insert(0, str(root / "app"))
        import compat_video
    except Exception as exc:  # noqa: BLE001
        problem("连 app/compat_video.py 都导入不了：%s" % exc)
        return
    for path in compat_video._ffmpeg_candidates():
        if path.is_file():
            ok("找到：%s（%.1f MB）" % (path, path.stat().st_size / 1024 / 1024))
        else:
            say("没有：%s" % path)
    try:
        ok("工具最后会用：%s" % compat_video.get_ffmpeg())
    except Exception as exc:  # noqa: BLE001
        problem("按这个顺序也找不到 ffmpeg：%s" % exc)


def check_package(root: Path) -> None:
    head("[1] 便携包结构")
    for rel in PACKAGE_FILES:
        path = root / rel
        if path.is_file():
            ok("%s（%.1f MB）" % (rel, path.stat().st_size / 1024 / 1024))
        else:
            problem("缺文件：%s —— 这个包没解压全" % rel)


def check_ffmpeg_file(folder: Path) -> Path | None:
    head("[2] ffmpeg 文件本体（转码、读拍摄时间都要用它）")
    say("期望位置：%s" % (folder / FF_NAME))
    if not folder.is_dir():
        problem("目录都不存在：%s —— 包没解压全，或被安全软件删掉了" % folder)
        return None
    entries = sorted(folder.iterdir())
    say("目录里现在有 %d 项：" % len(entries))
    for item in entries:
        size = item.stat().st_size if item.is_file() else 0
        say("     %-38s %9.1f MB" % (item.name, size / 1024 / 1024))
    ffmpeg = folder / FF_NAME
    if not ffmpeg.is_file():
        problem("没有 %s —— 包没解压全，或被安全软件删掉了" % FF_NAME)
        return None

    info = ffmpeg.stat()
    if info.st_size == FF_WANT_SIZE:
        ok("大小正确：%s 字节" % f"{info.st_size:,}")
    else:
        problem("大小不对：%s 字节（应为 %s）—— 解压时被截断" % (f"{info.st_size:,}", f"{FF_WANT_SIZE:,}"))

    attrs = getattr(info, "st_file_attributes", 0)
    for flag, label in (
        (0x1000, "OFFLINE（内容不在本机）"),
        (0x400000, "RECALL_ON_DATA_ACCESS（OneDrive 之类的云文件占位）"),
    ):
        if attrs & flag:
            problem("文件属性里有 %s —— 先把文件下载到本机再跑" % label)

    try:
        with ffmpeg.open("rb") as handle:
            magic = handle.read(2)
        if magic == b"MZ":
            ok("文件头是 MZ，确实是个 Windows 可执行文件")
        else:
            problem("文件头是 %r，不是 Windows 可执行文件 —— 内容坏了" % magic)
    except OSError as exc:
        problem("连读都读不了：%s" % exc)

    try:
        digest = hashlib.sha256(ffmpeg.read_bytes()).digest()
        got = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        if got == FF_WANT_SHA:
            ok("哈希和官方一致，逐字节完好")
        else:
            problem("哈希不一致：%s（应为 %s）—— 内容被改过或截断" % (got, FF_WANT_SHA))
    except OSError as exc:
        problem("算哈希时读文件失败：%s" % exc)

    if os.path.exists(str(ffmpeg) + ":Zone.Identifier"):
        note("这个文件带「从网上下载」标记：右键它 → 属性 → 勾「解除锁定」→ 确定，然后重新诊断。")
    else:
        ok("没有「从网上下载」标记")

    try:
        proc = subprocess.run(
            [str(ffmpeg), "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        text = ((proc.stdout or "") + (proc.stderr or "")).strip()
        if proc.returncode == 0 and text:
            ok("直接运行它成功：%s" % text.splitlines()[0].strip())
        else:
            problem("直接运行它失败（退出码 %s）：%s" % (proc.returncode, text[-300:] or "（没有任何输出）"))
            note("文件在但跑不起来：多半被杀毒软件拦了 —— 把便携包整个目录加进"
                 "「Windows 安全中心 → 病毒和威胁防护 → 排除项」，再重新诊断。"
                 "还不行就看 Windows 11 的「智能应用控制」是否开着，或问一下公司有没有应用白名单。")
    except Exception as exc:  # noqa: BLE001
        problem("直接运行它报错：%s" % exc)
        note("文件在但系统不让它跑：多半被杀毒软件拦了，或没解除锁定。")
    return ffmpeg


def check_imageio(folder: Path) -> None:
    head("[4] 工具自己是怎么找 ffmpeg 的")
    try:
        import imageio_ffmpeg
        from imageio_ffmpeg._utils import _get_bin_dir
    except Exception as exc:  # noqa: BLE001
        problem("导入 imageio_ffmpeg 失败：%s" % exc)
        return
    say("版本：%s" % getattr(imageio_ffmpeg, "__version__", "?"))
    try:
        where = Path(_get_bin_dir())
    except Exception as exc:  # noqa: BLE001
        problem("它算不出该去哪个目录找：%s" % exc)
        return
    say("它去找的目录：%s" % where)
    if where == folder:
        ok("和 [2] 里查的目录一致")
    else:
        note("它去找的目录和 [2] 不一样，注意这个差别。")
    try:
        ok("get_ffmpeg_exe() 拿到了：%s" % imageio_ffmpeg.get_ffmpeg_exe())
    except Exception as exc:  # noqa: BLE001
        problem("get_ffmpeg_exe() 仍然失败：%s" % exc)


def check_libs() -> None:
    head("[5] 依赖库")
    for name in LIBS:
        try:
            module = importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001
            problem("导入 %s 失败：%s" % (name, exc))
            continue
        try:
            # 走安装包元数据查版本；直接读 module.__version__ 会让 Flask 3.2 之前
            # 打一行 DeprecationWarning，报告里混进红字容易吓到现场同事。
            version = importlib.metadata.version(DIST_NAMES.get(name, name))
        except Exception:  # noqa: BLE001
            version = getattr(module, "VERSION", "") or ""
        ok("%-16s %s" % (name, version))


def check_environment(root: Path) -> None:
    head("[6] 临时目录、硬链接、磁盘")
    say("包所在位置：%s（盘符 %s）" % (root, root.drive or "?"))
    if str(root).startswith("\\\\"):
        problem("包在网络位置上（\\\\ 开头）——拷到本机磁盘再用，网络盘会拖慢甚至失败")
    try:
        usage = shutil.disk_usage(root)
        say("所在盘可用空间：%.1f GB" % (usage.free / 1024**3))
        if usage.free < 2 * 1024**3:
            problem("可用空间不到 2 GB —— 整理成数据集时每个视频要先写出 mp4 再删原片，先腾地方")
    except OSError as exc:
        say("查磁盘空间失败：%s" % exc)
    try:
        with tempfile.TemporaryDirectory(prefix="现场诊断-") as tmp:
            folder = Path(tmp)
            say("临时目录：%s" % folder)
            source = folder / "a.txt"
            source.write_text("x", encoding="utf-8")
            try:
                os.link(source, folder / "b.txt")
                ok("支持硬链接（中文路径转码要靠它）")
            except OSError as exc:
                problem("不支持硬链接（%s）—— 便携包别放在 FAT32/exFAT 分区，"
                        "也别直接在 U 盘、网络盘里跑；拷到本机 NTFS 磁盘再用" % exc)
    except OSError as exc:
        problem("临时目录不可用：%s" % exc)


def main() -> int:
    root = Path(__file__).resolve().parent
    report = root / "诊断报告.txt"
    original = sys.stdout
    try:
        handle = open(report, "w", encoding="utf-8-sig", newline="\n")
    except OSError as exc:
        print("写不了报告文件 %s：%s" % (report, exc))
        return _run_checks(root)
    sys.stdout = _Tee(original, handle)
    try:
        code = _run_checks(root)
    finally:
        sys.stdout = original
        handle.close()
    print()
    print("报告已写到：%s" % report)
    return code


def _run_checks(root: Path) -> int:
    print("=" * 62)
    print(" 数据标注工具 · 现场诊断报告")
    print("=" * 62)
    say("时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    say("这台电脑：%s %s (%s)" % (platform.system(), platform.release(), platform.machine()))
    say("Python：%s" % sys.version.split()[0])
    say("解释器：%s" % sys.executable)
    say("包目录：%s" % root)

    check_package(root)
    check_ffmpeg_file(root / FF_REL)
    check_candidates(root)
    check_imageio(root / FF_REL)
    check_libs()
    check_environment(root)

    head("[7] 结论")
    if problems:
        for item in problems:
            print("  [!!] " + item)
    else:
        print("  [OK] 这次没查出问题；如果工具还是报错，把这份报告和屏幕上的报错一起发给开发。")
    for item in notes:
        print("  ·  " + item)
    print()
    print("  把这份报告（诊断报告.txt）整篇发给开发就行，不要只发截图。")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
