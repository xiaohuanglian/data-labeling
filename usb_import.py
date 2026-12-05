"""Windows Explorer portable-device import for iPhones visible to the OS."""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


class UsbImportError(RuntimeError):
    pass


_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding $false
$shell = New-Object -ComObject Shell.Application
$computer = $shell.NameSpace(17)
$phones = @($computer.Items() | Where-Object {
    if (-not $_.IsFolder -or $_.IsFileSystem) { return $false }
    $model = $_.ExtendedProperty('System.Devices.ModelName')
    ($_.Name -match 'iPhone' -or $model -match 'iPhone')
})
function Result($value) {
    [IO.File]::WriteAllText($env:LABEL_USB_RESULT, (ConvertTo-Json -InputObject $value -Depth 8 -Compress), $utf8)
}
if ($phones.Count -ne 1) {
    Result @{ state = $(if ($phones.Count -eq 0) {'missing'} else {'multiple'}) }
    exit
}
function Videos($folder, $prefix, $depth) {
    if ($depth -gt 8 -or $null -eq $folder) { return }
    foreach ($item in $folder.Items()) {
        $id = $prefix + '/' + $item.Name
        if ($item.IsFolder) {
            Videos $item.GetFolder $id ($depth + 1)
        } else {
            $name = $item.ExtendedProperty('System.FileName')
            if (-not $name) { $name = $item.Name }
            $ext = $item.ExtendedProperty('System.FileExtension')
            if ($ext -and -not $name.EndsWith($ext, [StringComparison]::OrdinalIgnoreCase)) { $name += $ext }
            if ($name -notmatch '(?i)\.(mov|mp4|m4v|avi|mkv|webm)$') { continue }
            $size = $item.ExtendedProperty('System.Size')
            if (-not $size) { $size = $item.Size }
            $size = $size -as [long]
            # iPhone 视频在 MTP 上通常没有 Media.DateEncoded / Photo.DateTaken；
            # 资源管理器里能显示的那个日期来自 System.ItemDate，先查它。
            $when = $item.ExtendedProperty('System.ItemDate')
            if (-not $when) { $when = $item.ExtendedProperty('System.DateCreated') }
            if (-not $when) { $when = $item.ExtendedProperty('System.Media.DateEncoded') }
            if (-not $when) { $when = $item.ExtendedProperty('System.Photo.DateTaken') }
            if (-not $when) { $when = $item.ModifyDate }
            $date = $when -as [DateTime]
            # 时长单位是 100 纳秒，取不到就是 0（界面上不显示）
            $seconds = $item.ExtendedProperty('System.Media.Duration') -as [long]
            [PSCustomObject]@{
                id = $prefix + '/' + $name; name = $name; item = $item; size = $size
                date = $(if ($date -and $date.Year -ge 2000) { $date.ToString('yyyy-MM-dd HH:mm:ss') } else { '' })
                seconds = $(if ($seconds -and $seconds -gt 0) { [int]($seconds / 10000000) } else { 0 })
            }
        }
    }
}
$phone = $phones[0]
$videos = @(Videos $phone.GetFolder '' 0)
if ($env:LABEL_USB_MODE -eq 'scan') {
    Result @{ state='ok'; device=$phone.Name; videos=@($videos | Select-Object id,name,date,size,seconds) }
    exit
}
$request = Get-Content -Raw -Encoding UTF8 -LiteralPath $env:LABEL_USB_REQUEST | ConvertFrom-Json
if ($request.device -ne $phone.Name) { Result @{state='changed'}; exit }
$index = @{}
foreach ($video in $videos) { $index[$video.id] = $video }
foreach ($id in $request.ids) {
    if (-not $index.ContainsKey($id)) { Result @{state='changed'}; exit }
    if (-not $index[$id].size) { Result @{state='unknown_size'; file=$index[$id].name}; exit }
}
for ($n = 0; $n -lt $request.ids.Count; $n++) {
    $source = $index[$request.ids[$n]]
    $stage = [IO.Path]::Combine($request.output, ('_usb-' + $n))
    [void][IO.Directory]::CreateDirectory($stage)
    $target = $shell.NameSpace($stage)
    if ($null -eq $target) { throw 'Cannot open local import directory' }
    $target.CopyHere($source.item, 1044)
    $limit = [DateTime]::UtcNow.AddMinutes(8)
    $done = $false
    while ([DateTime]::UtcNow -lt $limit) {
        $files = @(Get-ChildItem -LiteralPath $stage -File)
        if ($files.Count -eq 1 -and $files[0].Length -eq $source.size) {
            try {
                $probe = [IO.File]::Open($files[0].FullName, 'Open', 'Read', 'None')
                $probe.Dispose()
                $done = $true
                break
            } catch [IO.IOException] {}
        }
        Start-Sleep -Milliseconds 250
    }
    if (-not $done) { Result @{state='timeout'; file=$source.name}; exit }
    $basename = $files[0].Name
    $targetPath = [IO.Path]::Combine($request.output, $basename)
    if ([IO.File]::Exists($targetPath)) {
        $basename = ('{0:D4}_{1}' -f $n, $basename)
        $targetPath = [IO.Path]::Combine($request.output, $basename)
    }
    [IO.File]::Move($files[0].FullName, $targetPath)
    [IO.Directory]::Delete($stage)
}
Result @{state='ok'; count=$request.ids.Count}
"""

_MESSAGES = {
    "missing": "未找到 iPhone。请解锁手机，确认数据线能传文件，在手机上点「信任」，然后重试。",
    "multiple": "检测到多台 iPhone。请只连接本次要导入的那一台。",
    "changed": "已连接的手机或文件列表发生变化。请重新读取这台手机。",
    "unknown_size": "Windows 无法确认这条视频的大小。请用 Windows「照片」导入该手机后选择原片文件夹。",
    "timeout": "复制超时。请保持手机解锁和连接，重新导入或用 Windows「照片」完成导入。",
}


def supported() -> bool:
    return sys.platform == "win32"


def _run(mode: str, request=None):
    if not supported():
        raise UsbImportError("USB 自动导入用于 Windows。可以先导出原片，再选择文件夹。")
    with tempfile.TemporaryDirectory(prefix="label-usb-") as folder:
        result = Path(folder) / "result.json"
        source = Path(folder) / "request.json"
        if request is not None:
            source.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
        env = {**os.environ, "LABEL_USB_MODE": mode, "LABEL_USB_RESULT": str(result),
               "LABEL_USB_REQUEST": str(source)}
        encoded = base64.b64encode(_SCRIPT.encode("utf-16-le")).decode("ascii")
        try:
            process = subprocess.run(
                ["powershell.exe", "-NoProfile", "-STA", "-NonInteractive", "-EncodedCommand", encoded],
                env=env, stdin=subprocess.DEVNULL, capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW, timeout=45 if mode == "scan" else 5400,
            )
            if process.returncode or not result.is_file():
                raise UsbImportError("Windows 无法读取手机。请重新连接，或先用「照片」导入。")
            answer = json.loads(result.read_text(encoding="utf-8"))
        except subprocess.TimeoutExpired as exc:
            raise UsbImportError("读取或复制超时。请重新连接后再试。") from exc
        except (OSError, ValueError) as exc:
            raise UsbImportError("无法启动 Windows USB 导入。可以先用「照片」导入。") from exc
    if answer.get("state") != "ok":
        message = _MESSAGES.get(answer.get("state"), "USB 导入失败，请重试。")
        if answer.get("file"):
            message += " 文件：" + answer["file"]
        raise UsbImportError(message)
    return answer


def scan():
    return _run("scan")


def import_selected(device: str, ids: list[str], slot: str):
    if slot not in {"A", "B"} or not device or not isinstance(ids, list) or not ids:
        raise UsbImportError("请先读取手机并勾选本次拍摄的视频。")
    if len(ids) > 1000 or any(not isinstance(value, str) or not value.startswith("/")
                              or not re.search(r"\.(mov|mp4|m4v|avi|mkv|webm)$", value, re.I) for value in ids):
        raise UsbImportError("导入列表有误，请重新读取手机。")
    if not supported():
        raise UsbImportError("USB 自动导入用于 Windows。")
    root = Path.home() / "Documents" / "动作采集标注" / "手机原片"
    root.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="主机位-" if slot == "A" else "相对机位-", dir=root))
    try:
        selected = list(dict.fromkeys(ids))
        answer = _run("copy", {"device": device, "ids": selected, "output": str(output)})
        if answer.get("count") != len(selected):
            raise UsbImportError("导入条数与勾选条数不一致，请重新导入。")
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise
    return {"folder": str(output), "count": answer["count"]}
