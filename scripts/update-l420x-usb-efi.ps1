# SPDX-License-Identifier: BSD-2-Clause-Patent
# Fast 3-second EFI updater for the L420x macOS 27.3 64 GB USB 3.0 drive (Run as Administrator).
# Updates ONLY Partition 1 (1 GiB FAT32 EFI) from usb_stage\EFI\*, preserving all 3 APFS partitions!

param(
    [Parameter(Mandatory=$false)]
    [int]$DiskNumber = -1,
    [string]$RepoRoot = ""
)

$ErrorActionPreference = "Stop"
if ([string]::IsNullOrEmpty($RepoRoot)) {
    $ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Definition }
    $RepoRoot = Split-Path -Parent $ScriptDir
}

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "请以【管理员身份】打开 PowerShell 运行此脚本！"
}

$StageEfi = Join-Path $RepoRoot "usb_stage\EFI"
if (-not (Test-Path (Join-Path $StageEfi "UniXNU\Payloads\kernel.macho"))) {
    throw "未找到 $StageEfi\UniXNU\Payloads\kernel.macho ！"
}

$usbDisks = @(Get-Disk | Where-Object { $_.BusType -eq "USB" })
if ($usbDisks.Count -eq 0) {
    throw "未检测到任何 USB 磁盘，请插入 64GB SanDisk Ultra USB 3.0 U 盘！"
}

if ($DiskNumber -lt 0) {
    if ($usbDisks.Count -eq 1) {
        $DiskNumber = [int]$usbDisks[0].Number
        Write-Host "自动选中唯一 USB 磁盘 #$DiskNumber : $($usbDisks[0].FriendlyName)" -ForegroundColor Cyan
    } else {
        $usbDisks | Format-Table Number, FriendlyName, @{Name="Size(GB)";Expression={[math]::Round($_.Size/1GB,2)}}, PartitionStyle -AutoSize
        $DiskNumber = [int](Read-Host "请输入要更新 EFI 引导文件的 USB 磁盘编号 (Number)")
    }
}

$disk = Get-Disk -Number $DiskNumber
if ($disk.BusType -ne "USB") {
    throw "安全拦截：磁盘 #$DiskNumber 不是 USB 磁盘！"
}

$pEfi = Get-Partition -DiskNumber $DiskNumber -PartitionNumber 1
$hadLetter = [bool]$pEfi.DriveLetter
if (-not $hadLetter) {
    Add-PartitionAccessPath -DiskNumber $DiskNumber -PartitionNumber 1 -AssignDriveLetter
    Start-Sleep -Milliseconds 500
    $pEfi = Get-Partition -DiskNumber $DiskNumber -PartitionNumber 1
}

if (-not $pEfi.DriveLetter) {
    throw "无法为 EFI 分区分配临时盘符，请重新拔插一次 U 盘后再试！"
}

$efiRoot = "$($pEfi.DriveLetter):\"
try {
    Write-Host "正在同步最新 EFI 与内核文件到 ${efiRoot}EFI ...（不改动任何 APFS 系统分区）" -ForegroundColor Cyan
    Copy-Item -Path $StageEfi -Destination $efiRoot -Recurse -Force
    Write-Host "EFI 更新完成！" -ForegroundColor Green
} finally {
    if (-not $hadLetter) {
        Remove-PartitionAccessPath -DiskNumber $DiskNumber -PartitionNumber 1 -AccessPath $efiRoot -ErrorAction SilentlyContinue
    }
}

Write-Host "`n已秒级更新 U 盘 EFI 内核与配置，现在可以直接插回 L420x 开机进入 macOS 27.3 桌面！" -ForegroundColor Green
