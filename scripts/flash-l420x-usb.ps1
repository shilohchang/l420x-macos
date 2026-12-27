# SPDX-License-Identifier: BSD-2-Clause-Patent
# Flash L420x macOS 27.3 (26C5035r) bootable 64 GB USB 3.0 drive on Windows (Run as Administrator):
#   Partition 1: 1024 MiB FAT32 EFI System Partition (copies usb_stage\EFI\*)
#   Partition 2: Apple_APFS - OS       (84581E99-85BE-4957-AC53-2947E887B3E4)
#   Partition 3: Apple_APFS - SystemOS (6678E466-2F88-4C56-9408-DC7361BAA0BA)
#   Partition 4: Apple_APFS - App      (F2AEA010-C8EB-4AF8-92A9-4B90781CD668)
#
# Designed for removable USB 3.0 drives (RMB=1, e.g. SanDisk Ultra USB 3.0) on Windows 10/11:
#   - Clear-Disk on RMB=1 media leaves PartitionStyle as MBR (so Initialize-Disk throws 41001, and VDS
#     often refuses GPT conversion on RMB=1 removable media).
#   - Creating & formatting Partition 1 (1 GiB FAT32 at 1 MiB offset) works identically on MBR or GPT,
#     streaming OS/SystemOS/App into unallocated space avoids Windows partmgr Access Denied, and writing
#     a complete UEFI Protective MBR + Primary & Backup GPT (WriteFullGpt) converts the drive cleanly to
#     GPT without touching a single byte of Partition 1 (FAT32 EFI) or Partitions 2..4 (APFS NXSB).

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

Add-Type -TypeDefinition @"
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

public static class L420xGptHelper
{
    private static readonly uint[] CrcTable = BuildCrcTable();
    private const uint IOCTL_DISK_UPDATE_PROPERTIES = 0x00070140;

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool DeviceIoControl(
        SafeFileHandle hDevice,
        uint dwIoControlCode,
        IntPtr lpInBuffer,
        uint nInBufferSize,
        IntPtr lpOutBuffer,
        uint nOutBufferSize,
        out uint lpBytesReturned,
        IntPtr lpOverlapped);

    private static uint[] BuildCrcTable()
    {
        uint[] table = new uint[256];
        for (uint i = 0; i < 256; i++)
        {
            uint c = i;
            for (int k = 0; k < 8; k++)
                c = ((c & 1) != 0) ? (0xEDB88320u ^ (c >> 1)) : (c >> 1);
            table[i] = c;
        }
        return table;
    }

    public static uint ComputeCrc32(byte[] data, int offset, int count)
    {
        uint crc = 0xFFFFFFFFu;
        for (int i = 0; i < count; i++)
            crc = CrcTable[(crc ^ data[offset + i]) & 0xFF] ^ (crc >> 8);
        return crc ^ 0xFFFFFFFFu;
    }

    public static void UpdateDiskProperties(FileStream fs)
    {
        uint ret;
        DeviceIoControl(fs.SafeFileHandle, IOCTL_DISK_UPDATE_PROPERTIES, IntPtr.Zero, 0, IntPtr.Zero, 0, out ret, IntPtr.Zero);
    }

    public static void WriteFullGpt(
        Stream diskStream,
        long totalDiskBytes,
        int sectorSize,
        Guid[] typeGuids,
        long[] byteOffsets,
        long[] byteSizes,
        string[] names)
    {
        if (typeGuids.Length != byteOffsets.Length || byteOffsets.Length != byteSizes.Length || byteSizes.Length != names.Length)
            throw new ArgumentException("Mismatched partition arrays.");

        ulong totalSectors = checked((ulong)(totalDiskBytes / sectorSize));
        uint numEntries = 128;
        uint entrySize  = 128;
        int arrayBytesRaw = (int)(numEntries * entrySize); // 16384 bytes
        int arraySectors  = (arrayBytesRaw + sectorSize - 1) / sectorSize; // 32 sectors @ 512B, 4 sectors @ 4096B
        int arrayBytesAligned = arraySectors * sectorSize;

        ulong priHdrLba    = 1UL;
        ulong priEntryLba  = 2UL;
        ulong firstUsable  = priEntryLba + (ulong)arraySectors; // LBA 34 @ 512B
        ulong bakHdrLba    = totalSectors - 1UL;
        ulong bakEntryLba  = bakHdrLba - (ulong)arraySectors;
        ulong lastUsable   = bakEntryLba - 1UL;

        // 1. Build 128-entry GPT Partition Entry Array
        byte[] entries = new byte[arrayBytesAligned];
        for (int i = 0; i < byteOffsets.Length; i++)
        {
            if ((byteOffsets[i] % sectorSize) != 0 || (byteSizes[i] % sectorSize) != 0)
                throw new InvalidOperationException("Partition offset/size not sector-aligned: " + names[i]);

            ulong firstLba = checked((ulong)(byteOffsets[i] / sectorSize));
            ulong countLba = checked((ulong)(byteSizes[i] / sectorSize));
            ulong lastLba  = firstLba + countLba - 1UL;
            if (firstLba < firstUsable || lastLba > lastUsable)
                throw new InvalidOperationException(
                    string.Format("Partition {0} LBA [{1}..{2}] outside usable GPT range [{3}..{4}].",
                        names[i], firstLba, lastLba, firstUsable, lastUsable));

            int off = i * (int)entrySize;
            byte[] typeBytes = typeGuids[i].ToByteArray();
            byte[] uniqBytes = Guid.NewGuid().ToByteArray();
            Buffer.BlockCopy(typeBytes, 0, entries, off, 16);
            Buffer.BlockCopy(uniqBytes, 0, entries, off + 16, 16);
            Buffer.BlockCopy(BitConverter.GetBytes(firstLba), 0, entries, off + 32, 8);
            Buffer.BlockCopy(BitConverter.GetBytes(lastLba),  0, entries, off + 40, 8);
            Buffer.BlockCopy(BitConverter.GetBytes(0UL),      0, entries, off + 48, 8);

            byte[] nameBytes = Encoding.Unicode.GetBytes(names[i]);
            Buffer.BlockCopy(nameBytes, 0, entries, off + 56, Math.Min(nameBytes.Length, 72));
        }

        uint entriesCrc = ComputeCrc32(entries, 0, arrayBytesRaw);
        byte[] diskGuid = Guid.NewGuid().ToByteArray();
        int hdrSize = 92;

        // 2. Build Primary GPT Header (LBA 1)
        byte[] priHdr = new byte[sectorSize];
        Buffer.BlockCopy(Encoding.ASCII.GetBytes("EFI PART"), 0, priHdr, 0, 8);
        Buffer.BlockCopy(BitConverter.GetBytes(0x00010000u),  0, priHdr, 8, 4);  // Revision 1.0
        Buffer.BlockCopy(BitConverter.GetBytes(hdrSize),      0, priHdr, 12, 4); // HeaderSize = 92
        Buffer.BlockCopy(BitConverter.GetBytes(0u),           0, priHdr, 16, 4); // HeaderCRC32 = 0
        Buffer.BlockCopy(BitConverter.GetBytes(0u),           0, priHdr, 20, 4); // Reserved = 0
        Buffer.BlockCopy(BitConverter.GetBytes(priHdrLba),    0, priHdr, 24, 8); // MyLBA = 1
        Buffer.BlockCopy(BitConverter.GetBytes(bakHdrLba),    0, priHdr, 32, 8); // AlternateLBA
        Buffer.BlockCopy(BitConverter.GetBytes(firstUsable),  0, priHdr, 40, 8); // FirstUsableLBA
        Buffer.BlockCopy(BitConverter.GetBytes(lastUsable),   0, priHdr, 48, 8); // LastUsableLBA
        Buffer.BlockCopy(diskGuid,                            0, priHdr, 56, 16);// DiskGUID
        Buffer.BlockCopy(BitConverter.GetBytes(priEntryLba),  0, priHdr, 72, 8); // PartitionEntryLBA = 2
        Buffer.BlockCopy(BitConverter.GetBytes(numEntries),   0, priHdr, 80, 4); // NumberOfPartitionEntries = 128
        Buffer.BlockCopy(BitConverter.GetBytes(entrySize),    0, priHdr, 84, 4); // SizeOfPartitionEntry = 128
        Buffer.BlockCopy(BitConverter.GetBytes(entriesCrc),   0, priHdr, 88, 4); // PartitionEntryArrayCRC32
        uint priHdrCrc = ComputeCrc32(priHdr, 0, hdrSize);
        Buffer.BlockCopy(BitConverter.GetBytes(priHdrCrc),    0, priHdr, 16, 4);

        // 3. Build Backup GPT Header (Last LBA)
        byte[] bakHdr = new byte[sectorSize];
        Buffer.BlockCopy(priHdr, 0, bakHdr, 0, sectorSize);
        Buffer.BlockCopy(BitConverter.GetBytes(0u),          0, bakHdr, 16, 4);
        Buffer.BlockCopy(BitConverter.GetBytes(bakHdrLba),   0, bakHdr, 24, 8); // MyLBA = LastLBA
        Buffer.BlockCopy(BitConverter.GetBytes(priHdrLba),   0, bakHdr, 32, 8); // AlternateLBA = 1
        Buffer.BlockCopy(BitConverter.GetBytes(bakEntryLba), 0, bakHdr, 72, 8); // PartitionEntryLBA = LastLBA - 32
        uint bakHdrCrc = ComputeCrc32(bakHdr, 0, hdrSize);
        Buffer.BlockCopy(BitConverter.GetBytes(bakHdrCrc),   0, bakHdr, 16, 4);

        // 4. Build UEFI Protective MBR (LBA 0)
        byte[] pmbr = new byte[sectorSize];
        int p0 = 446;
        pmbr[p0 + 0] = 0x00; // BootIndicator
        pmbr[p0 + 1] = 0x00; // StartingCHS (0x000200 per UEFI spec Table 5-2)
        pmbr[p0 + 2] = 0x02;
        pmbr[p0 + 3] = 0x00;
        pmbr[p0 + 4] = 0xEE; // OSIndicator = GPT Protective
        pmbr[p0 + 5] = 0xFF; // EndingCHS
        pmbr[p0 + 6] = 0xFF;
        pmbr[p0 + 7] = 0xFF;
        uint pmbrSize = (totalSectors - 1UL > 0xFFFFFFFFUL) ? 0xFFFFFFFFu : (uint)(totalSectors - 1UL);
        Buffer.BlockCopy(BitConverter.GetBytes(1u),       0, pmbr, p0 + 8,  4); // StartingLBA = 1
        Buffer.BlockCopy(BitConverter.GetBytes(pmbrSize), 0, pmbr, p0 + 12, 4); // SizeInLBA
        pmbr[510] = 0x55;
        pmbr[511] = 0xAA;

        // 5. Write Backup Entries + Backup Header + Primary Entries + Primary Header + Protective MBR
        diskStream.Seek(checked((long)bakEntryLba * sectorSize), SeekOrigin.Begin);
        diskStream.Write(entries, 0, arrayBytesAligned);

        diskStream.Seek(checked((long)bakHdrLba * sectorSize), SeekOrigin.Begin);
        diskStream.Write(bakHdr, 0, sectorSize);

        diskStream.Seek(checked((long)priEntryLba * sectorSize), SeekOrigin.Begin);
        diskStream.Write(entries, 0, arrayBytesAligned);

        diskStream.Seek(checked((long)priHdrLba * sectorSize), SeekOrigin.Begin);
        diskStream.Write(priHdr, 0, sectorSize);

        diskStream.Seek(0L, SeekOrigin.Begin);
        diskStream.Write(pmbr, 0, sectorSize);

        diskStream.Flush();
    }
}
"@

if ($DiskNumber -eq -999) {
    return
}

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
        throw "未找到 $p ，请先确认系统镜像已准备就绪！"
    }
}
foreach ($reqPayload in @("kernel.macho", "kernel.macho.adt", "kernel.macho.trustcache", "kernel.macho.gpuaddon", "scratch-data.img")) {
    $p = Join-Path $StageEfi "UniXNU\Payloads\$reqPayload"
    if (-not (Test-Path $p)) {
        throw "未找到桌面启动文件 $p ！"
    }
}

# 2. List USB disks only (NEVER allow non-USB disks!)
$usbDisks = @(Get-Disk | Where-Object { $_.BusType -eq "USB" })
if ($usbDisks.Count -eq 0) {
    throw "未检测到任何 USB 磁盘，请插入 64GB SanDisk Ultra USB 3.0 U 盘！"
}

Write-Host "`n检测到的 USB 磁盘列表：" -ForegroundColor Cyan
$usbDisks | Format-Table Number, FriendlyName, @{Name="Size(GB)";Expression={[math]::Round($_.Size/1GB,2)}}, LogicalSectorSize, PartitionStyle, OperationalStatus -AutoSize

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

$sectorSize = [int]$disk.LogicalSectorSize
if ($sectorSize -ne 512 -and $sectorSize -ne 4096) {
    throw "不支持的逻辑扇区大小: $sectorSize"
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
Write-Host "  分区 1 (FAT32 EFI) : 1.00 GiB  (GUI菜单 + kernel.macho + trustcache + gpuaddon + scratch-data.img)"
Write-Host ("  分区 2 (APFS OS)   : {0:N2} GiB (Root System Volume)" -f ($osSizeAligned  / 1GB))
Write-Host ("  分区 3 (SystemOS)  : 2.72 GiB (Cryptex1 dyld_shared_cache)")
Write-Host ("  分区 4 (AppOS)     : 0.05 GiB (Cryptex1 Safari/App)")
$confirm = Read-Host "确认清空该 U 盘所有数据并开始写入？输入 YES 继续"
if ($confirm -ne "YES") {
    Write-Host "已取消。"
    exit 0
}

# 3. Clean disk & create Partition 1 (1 GiB FAT32 EFI)
Write-Host "`n[1/4] 正在清空旧分区并制作 1 GiB FAT32 EFI 引导分区..." -ForegroundColor Cyan
if ($disk.IsReadOnly) {
    Set-Disk -Number $DiskNumber -IsReadOnly $false
}
if ($disk.IsOffline) {
    Set-Disk -Number $DiskNumber -IsOffline $false
}
Clear-Disk -Number $DiskNumber -RemoveData -RemoveOEM -Confirm:$false

# On RMB=1 removable flash drives, Clear-Disk leaves PartitionStyle as MBR (already initialized).
# Only call Initialize-Disk if the disk is actually RAW.
$disk = Get-Disk -Number $DiskNumber
if ($disk.PartitionStyle -eq "RAW") {
    Initialize-Disk -Number $DiskNumber -PartitionStyle GPT
}

# Remove any auto-created MSR partition if present
Get-Partition -DiskNumber $DiskNumber -ErrorAction SilentlyContinue | Remove-Partition -Confirm:$false -ErrorAction SilentlyContinue

$pEfi = New-Partition -DiskNumber $DiskNumber -Size $efiSize -AssignDriveLetter
Format-Volume -Partition $pEfi -FileSystem FAT32 -NewFileSystemLabel "L420XEFI" -Confirm:$false | Out-Null
$efiLetter = "$($pEfi.DriveLetter):"
Write-Host "  正在复制 EFI 引导文件与桌面运行时到 $efiLetter\EFI ..."
Copy-Item -Path $StageEfi -Destination "$efiLetter\" -Recurse -Force

# Record exact Partition 1 offset + size, then release its drive letter so Windows unlocks the disk
$pEfi = Get-Partition -DiskNumber $DiskNumber -PartitionNumber $pEfi.PartitionNumber
$efiOffset = [int64]$pEfi.Offset
$efiActualSize = [int64]$pEfi.Size
Remove-PartitionAccessPath -DiskNumber $DiskNumber -PartitionNumber $pEfi.PartitionNumber -AccessPath "$efiLetter\" -ErrorAction SilentlyContinue

$p1End     = $efiOffset + $efiActualSize
$osOffset  = [int64]([math]::Ceiling($p1End / [double]$MB) * $MB)
$sysOffset = $osOffset  + $osSizeAligned
$appOffset = $sysOffset + $sysSizeAligned

Write-Host ("  EFI 分区范围     : 0x{0:X} .. 0x{1:X} ({2:N2} MiB)" -f $efiOffset, $p1End, ($efiActualSize / 1MB))
Write-Host ("  OS.apfs 写入偏移 : 0x{0:X} ({1:N2} GiB)" -f $osOffset,  ($osSizeAligned  / 1GB))
Write-Host ("  SystemOS 偏移    : 0x{0:X} ({1:N2} GiB)" -f $sysOffset, ($sysSizeAligned / 1GB))
Write-Host ("  App.apfs 偏移    : 0x{0:X} ({1:N2} GiB)" -f $appOffset, ($appSizeAligned / 1GB))

# 4. Stream-write OS.apfs, SystemOS.apfs, App.apfs into unallocated space on \\.\PhysicalDriveN
function Write-RawImage {
    param(
        [System.IO.FileStream]$DiskStream,
        [int64]$TargetOffset,
        [int64]$PartSize,
        [System.IO.FileInfo]$SourceFile,
        [string]$Label
    )
    if ($SourceFile.Length -gt $PartSize) {
        throw "$Label 镜像大小 ($($SourceFile.Length)) 超过分区大小 ($PartSize)！"
    }
    Write-Host "`n[写入 $Label] $($SourceFile.Name) ($([math]::Round($SourceFile.Length/1GB,2)) GiB) @ 0x$($TargetOffset.ToString('X')) ..." -ForegroundColor Cyan

    $bufSize = 8 * 1024 * 1024
    $buf = New-Object byte[] $bufSize
    $inStream = [System.IO.File]::OpenRead($SourceFile.FullName)
    try {
        [void]$DiskStream.Seek($TargetOffset, [System.IO.SeekOrigin]::Begin)
        $total = $SourceFile.Length
        $done  = 0L
        $sw    = [System.Diagnostics.Stopwatch]::StartNew()
        $lastReport = 0L

        while ($done -lt $total) {
            $toRead = [int][math]::Min([int64]$bufSize, $total - $done)
            $read = $inStream.Read($buf, 0, $toRead)
            if ($read -le 0) { throw "读取 $($SourceFile.FullName) 提前结束！" }
            $alignedWrite = [int]([math]::Ceiling($read / 4096.0) * 4096)
            if ($alignedWrite -gt $read) {
                [System.Array]::Clear($buf, $read, $alignedWrite - $read)
            }
            $DiskStream.Write($buf, 0, $alignedWrite)
            $done += $read
            if (($done - $lastReport) -ge (256L * 1024 * 1024) -or $done -eq $total) {
                $lastReport = $done
                $sec = [math]::Max(0.1, $sw.Elapsed.TotalSeconds)
                $mbps = ($done / 1MB) / $sec
                $pct = ($done * 100.0) / $total
                Write-Host ("  {0}: {1:N1}% ({2:N2} / {3:N2} GiB) @ {4:N1} MB/s" -f $Label, $pct, ($done/1GB), ($total/1GB), $mbps)
            }
        }
        $DiskStream.Flush()
    } finally {
        $inStream.Dispose()
    }
}

$totalDiskBytes = [int64](Get-Disk -Number $DiskNumber).Size
$devPath = "\\.\PhysicalDrive$DiskNumber"
$diskStream = New-Object System.IO.FileStream($devPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::ReadWrite)
try {
    Write-Host "`n[2/4] 正在向未分配扇区高速写入 3 个 macOS 27.3 APFS 容器镜像..." -ForegroundColor Cyan
    Write-RawImage -DiskStream $diskStream -TargetOffset $osOffset  -PartSize $osSizeAligned  -SourceFile $osFile  -Label "OS (Root)"
    Write-RawImage -DiskStream $diskStream -TargetOffset $sysOffset -PartSize $sysSizeAligned -SourceFile $sysFile -Label "SystemOS (Cryptex)"
    Write-RawImage -DiskStream $diskStream -TargetOffset $appOffset -PartSize $appSizeAligned -SourceFile $appFile -Label "AppOS (Safari)"

    Write-Host "`n[3/4] 正在写入 UEFI Protective MBR + 主/备 GPT 分区表 (ESP + 3x Apple_APFS)..." -ForegroundColor Cyan
    $espGuid  = [Guid]"c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
    $apfsGuid = [Guid]"7c3457ef-0000-11aa-aa11-00306543ecac"
    [L420xGptHelper]::WriteFullGpt(
        $diskStream,
        $totalDiskBytes,
        $sectorSize,
        [Guid[]]@($espGuid, $apfsGuid, $apfsGuid, $apfsGuid),
        [long[]]@($efiOffset, $osOffset, $sysOffset, $appOffset),
        [long[]]@($efiActualSize, $osSizeAligned, $sysSizeAligned, $appSizeAligned),
        [string[]]@("L420XEFI", "macOS-OS", "macOS-SystemOS", "macOS-App")
    )
    [L420xGptHelper]::UpdateDiskProperties($diskStream)

    Write-Host "`n[4/4] 正在回读校验 FAT32 EFI 与 3 个 APFS 容器超级块 (NXSB)..." -ForegroundColor Cyan
    $chk = New-Object byte[] 4096
    [void]$diskStream.Seek($efiOffset, [System.IO.SeekOrigin]::Begin)
    $rEfi = $diskStream.Read($chk, 0, 512)
    if ($rEfi -ne 512 -or $chk[510] -ne 0x55 -or $chk[511] -ne 0xAA) {
        throw "FAT32 EFI 引导扇区签名校验失败！"
    }
    Write-Host ("  [OK] EFI      @ 0x{0:X} -> FAT32 引导扇区 0x55AA 校验通过！" -f $efiOffset) -ForegroundColor Green

    foreach ($item in @(
        @{ Name = "OS";       Offset = $osOffset  },
        @{ Name = "SystemOS"; Offset = $sysOffset },
        @{ Name = "App";      Offset = $appOffset }
    )) {
        [void]$diskStream.Seek([int64]$item.Offset, [System.IO.SeekOrigin]::Begin)
        $r = $diskStream.Read($chk, 0, 4096)
        $magic = [System.Text.Encoding]::ASCII.GetString($chk, 32, 4)
        if ($r -ne 4096 -or $magic -ne "NXSB") {
            throw "$($item.Name) 分区超级块校验失败（期望 NXSB，实际 '$magic'）！"
        }
        Write-Host ("  [OK] {0,-8} @ 0x{1:X} -> APFS Superblock 'NXSB' 校验通过！" -f $item.Name, $item.Offset) -ForegroundColor Green
    }
} finally {
    $diskStream.Dispose()
}

Write-Host "`n========================================================" -ForegroundColor Green
Write-Host "macOS 27.3 (arm64e, L420x) 64GB USB 3.0 启动盘制作完成！" -ForegroundColor Green
Write-Host "请直接拔出或安全弹出 U 盘，插到华为擎云 L420x 上（同时插上无线键鼠接收器）开机：" -ForegroundColor Green
Write-Host "  - 启动菜单将显示 GUI 界面：Boot macOS 27.3 Desktop (arm64e, L420x)" -ForegroundColor Green
Write-Host "  - 预置管理员账户：icy    密码：1 （已开启自动登录并跳过设置向导）" -ForegroundColor Green
Write-Host "========================================================" -ForegroundColor Green
