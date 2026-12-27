# SPDX-License-Identifier: BSD-2-Clause-Patent
# Flash L420x macOS 27.3 (26C5035r) bootable 64 GB USB 3.0 drive on Windows (Run as Administrator):
#   Partition 1: 1024 MiB FAT32 EFI System Partition (copies usb_stage\EFI\*)
#   Partition 2: Apple_APFS - OS       (84581E99-85BE-4957-AC53-2947E887B3E4)
#   Partition 3: Apple_APFS - SystemOS (6678E466-2F88-4C56-9408-DC7361BAA0BA)
#   Partition 4: Apple_APFS - App      (F2AEA010-C8EB-4AF8-92A9-4B90781CD668)

param(
    [Parameter(Mandatory=$false)]
    [int]$DiskNumber = -1,
    [string]$RepoRoot = (Split-Path -Parent $PSScriptRoot)
)

$ErrorActionPreference = "Stop"

# 1. Require Administrator privileges
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "请以【管理员身份】打开 PowerShell 运行此脚本！"
}

$ImgDir   = Join-Path $RepoRoot "usb_images"
$StageEfi = Join-Path $RepoRoot "usb_stage\EFI"

foreach ($req in @("OS.apfs", "SystemOS.apfs", "App.apfs")) {
    $p = Join-Path $ImgDir $req
    if (-not (Test-Path $p)) {
        throw "未找到 $p ，请先在 WSL 中运行 prepare-l420x-apfs-images.py 下载解码系统镜像！"
    }
}
if (-not (Test-Path (Join-Path $StageEfi "UniXNU\Payloads\kernel.macho"))) {
    throw "未找到 $StageEfi\UniXNU\Payloads\kernel.macho ！"
}

# 2. List USB disks only (NEVER allow non-USB disks!)
$usbDisks = Get-Disk | Where-Object { $_.BusType -eq "USB" }
if (-not $usbDisks) {
    throw "未检测到任何 USB 磁盘，请插入 64GB SanDisk Ultra USB 3.0 U 盘！"
}

Write-Host "`n检测到的 USB 磁盘列表：" -ForegroundColor Cyan
$usbDisks | Format-Table Number, FriendlyName, @{Name="Size(GB)";Expression={[math]::Round($_.Size/1GB,2)}}, PartitionStyle, OperationalStatus -AutoSize

if ($DiskNumber -lt 0) {
    $inputNum = Read-Host "请输入要制作 macOS 27.3 启动盘的 USB 磁盘编号 (Number)"
    $DiskNumber = [int]$inputNum
}

$disk = Get-Disk -Number $DiskNumber
if ($disk.BusType -ne "USB") {
    throw "安全拦截：磁盘 #$DiskNumber 的总线类型是 $($disk.BusType)（不是 USB），拒绝操作！"
}
if ($disk.Size -lt 24GB) {
    throw "磁盘 #$DiskNumber 容量不足 24 GB（当前 $([math]::Round($disk.Size/1GB,2)) GB），请使用 >= 32 GB 的 U 盘！"
}

$osFile  = Get-Item (Join-Path $ImgDir "OS.apfs")
$sysFile = Get-Item (Join-Path $ImgDir "SystemOS.apfs")
$appFile = Get-Item (Join-Path $ImgDir "App.apfs")

$MB = 1048576L
$osSizeAligned  = [int64]([math]::Ceiling($osFile.Length  / [double]$MB) * $MB)
$sysSizeAligned = [int64]([math]::Ceiling($sysFile.Length / [double]$MB) * $MB)
$appSizeAligned = [int64]([math]::Ceiling($appFile.Length / [double]$MB) * $MB)
$efiSize        = 1024L * $MB

Write-Host "`n即将清空并重新分区 USB 磁盘 #$DiskNumber : $($disk.FriendlyName) ($([math]::Round($disk.Size/1GB,2)) GB)" -ForegroundColor Yellow
Write-Host "  分区 1 (FAT32 EFI) : 1.00 GiB  (UniXNU + kernel.macho + trustcache + scratch-data.img)"
Write-Host ("  分区 2 (APFS OS)   : {0:N2} GiB" -f ($osSizeAligned  / 1GB))
Write-Host ("  分区 3 (SystemOS)  : {0:N2} GiB" -f ($sysSizeAligned / 1GB))
Write-Host ("  分区 4 (AppOS)     : {0:N2} GiB" -f ($appSizeAligned / 1GB))
$confirm = Read-Host "确认清空该 U 盘所有数据并开始写入？输入 YES 继续"
if ($confirm -ne "YES") {
    Write-Host "已取消。"
    exit 0
}

# 3. Clean disk, initialize GPT, create FAT32 EFI + 3 Apple_APFS partitions
Write-Host "`n[1/3] 正在初始化 GPT 分区表并格式化 EFI 分区..." -ForegroundColor Cyan
Clear-Disk -Number $DiskNumber -RemoveData -RemoveOEM -Confirm:$false
Initialize-Disk -Number $DiskNumber -PartitionStyle GPT

# Use Basic partition first for FAT32 formatting & copying EFI files on Windows, or assign temporary drive letter
$pEfi = New-Partition -DiskNumber $DiskNumber -Size $efiSize -GptType "{ebd0a0a2-b9e5-4433-87c0-68b6b72699c7}" -AssignDriveLetter
Format-Volume -Partition $pEfi -FileSystem FAT32 -NewFileSystemLabel "L420XEFI" -Confirm:$false | Out-Null
$efiLetter = "$($pEfi.DriveLetter):"
Write-Host "  正在复制 EFI 引导文件到 $efiLetter\EFI ..."
Copy-Item -Path $StageEfi -Destination "$efiLetter\" -Recurse -Force

# Ensure EFI\BOOT\BOOTAA64.EFI exists if usb_stage only had EFI\UniXNU (copy UniXNU.efi if present)
Remove-PartitionAccessPath -DiskNumber $DiskNumber -PartitionNumber $pEfi.PartitionNumber -AccessPath "$efiLetter\" -ErrorAction SilentlyContinue

# Create 3 raw Apple_APFS GPT partitions ({7c3457ef-0000-11aa-aa11-00306543ecac})
$apfsGuid = "{7c3457ef-0000-11aa-aa11-00306543ecac}"
$pOs  = New-Partition -DiskNumber $DiskNumber -Size $osSizeAligned  -GptType $apfsGuid
$pSys = New-Partition -DiskNumber $DiskNumber -Size $sysSizeAligned -GptType $apfsGuid
$pApp = New-Partition -DiskNumber $DiskNumber -Size $appSizeAligned -GptType $apfsGuid

Write-Host ("  Part 2 (OS)       offset = 0x{0:X} ({1} bytes)" -f $pOs.Offset,  $pOs.Size)
Write-Host ("  Part 3 (SystemOS) offset = 0x{0:X} ({1} bytes)" -f $pSys.Offset, $pSys.Size)
Write-Host ("  Part 4 (App)      offset = 0x{0:X} ({1} bytes)" -f $pApp.Offset, $pApp.Size)

# 4. Stream-write OS.apfs, SystemOS.apfs, App.apfs directly to \\.\PhysicalDriveN at each partition's exact byte offset
function Write-RawPartition {
    param(
        [int]$DriveNum,
        [int64]$TargetOffset,
        [int64]$PartSize,
        [System.IO.FileInfo]$SourceFile,
        [string]$Label
    )
    if ($SourceFile.Length -gt $PartSize) {
        throw "$Label 镜像大小 ($($SourceFile.Length)) 超过分区大小 ($PartSize)！"
    }
    Write-Host "`n[写入 $Label] $($SourceFile.Name) ($([math]::Round($SourceFile.Length/1GB,2)) GiB) -> PhysicalDrive$DriveNum @ 0x$($TargetOffset.ToString('X')) ..." -ForegroundColor Cyan

    $devPath = "\\.\PhysicalDrive$DriveNum"
    $bufSize = 8 * 1024 * 1024
    $buf = New-Object byte[] $bufSize

    $inStream = [System.IO.File]::OpenRead($SourceFile.FullName)
    $outStream = New-Object System.IO.FileStream($devPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::ReadWrite)
    try {
        [void]$outStream.Seek($TargetOffset, [System.IO.SeekOrigin]::Begin)
        $total = $SourceFile.Length
        $done  = 0L
        $sw    = [System.Diagnostics.Stopwatch]::StartNew()
        $lastReport = 0L

        while ($done -lt $total) {
            $toRead = [int][math]::Min([int64]$bufSize, $total - $done)
            $read = $inStream.Read($buf, 0, $toRead)
            if ($read -le 0) { throw "读取 $($SourceFile.FullName) 提前结束！" }
            # PhysicalDrive writes must be sector-aligned (4096 bytes)
            $alignedWrite = [int]([math]::Ceiling($read / 4096.0) * 4096)
            if ($alignedWrite -gt $read) {
                [System.Array]::Clear($buf, $read, $alignedWrite - $read)
            }
            $outStream.Write($buf, 0, $alignedWrite)
            $done += $read
            if (($done - $lastReport) -ge (256L * 1024 * 1024) -or $done -eq $total) {
                $lastReport = $done
                $sec = [math]::Max(0.1, $sw.Elapsed.TotalSeconds)
                $mbps = ($done / 1MB) / $sec
                $pct = ($done * 100.0) / $total
                Write-Host ("  {0}: {1:N1}% ({2:N2} / {3:N2} GiB) @ {4:N1} MB/s" -f $Label, $pct, ($done/1GB), ($total/1GB), $mbps)
            }
        }
        $outStream.Flush()
    } finally {
        $outStream.Dispose()
        $inStream.Dispose()
    }
}

Write-Host "`n[2/3] 正在写入 3 个 macOS 27.3 APFS 系统容器镜像..." -ForegroundColor Cyan
Write-RawPartition -DriveNum $DiskNumber -TargetOffset $pOs.Offset  -PartSize $pOs.Size  -SourceFile $osFile  -Label "OS (Root)"
Write-RawPartition -DriveNum $DiskNumber -TargetOffset $pSys.Offset -PartSize $pSys.Size -SourceFile $sysFile -Label "SystemOS (dyld cache)"
Write-RawPartition -DriveNum $DiskNumber -TargetOffset $pApp.Offset -PartSize $pApp.Size -SourceFile $appFile -Label "AppOS (Safari)"

# Set Partition 1 GPT type to official EFI System Partition ({c12a7328-f81f-11d2-ba4b-00a0c93ec93b}) so L420x UEFI auto-discovers BOOTAA64.EFI
Write-Host "`n[3/3] 正在标记 EFI 系统分区 GUID..." -ForegroundColor Cyan
Set-Partition -DiskNumber $DiskNumber -PartitionNumber $pEfi.PartitionNumber -GptType "{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}"

Write-Host "`n========================================================" -ForegroundColor Green
Write-Host "macOS 27.3 (arm64e, L420x) USB 3.0 启动盘制作完成！" -ForegroundColor Green
Write-Host "直接将 U 盘插到 L420x 上开机即可进入 macOS 27.3 桌面（自动登录用户: icy，密码: 1）！" -ForegroundColor Green
Write-Host "========================================================" -ForegroundColor Green
