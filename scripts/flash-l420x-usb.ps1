# SPDX-License-Identifier: BSD-2-Clause-Patent
# Flash L420x macOS 27.3 (26C5035r) bootable 64 GB USB 3.0 drive on Windows (Run as Administrator):
#   Partition 1: 1024 MiB FAT32 EFI System Partition (copies usb_stage\EFI\*)
#   Partition 2: Apple_APFS - OS       (84581E99-85BE-4957-AC53-2947E887B3E4)
#   Partition 3: Apple_APFS - SystemOS (6678E466-2F88-4C56-9408-DC7361BAA0BA)
#   Partition 4: Apple_APFS - App      (F2AEA010-C8EB-4AF8-92A9-4B90781CD668)
#
# Why unallocated-first + direct GPT update:
#   1. Windows 10/11 partmgr blocks raw writes to \\.\PhysicalDriveN inside active VDS partitions (Access Denied).
#   2. Windows VDS (New-Partition) zeroes the first 4 KiB of newly created partitions, which would wipe APFS NXSB.
#   Writing OS/SystemOS/App into unallocated space right after Partition 1 and then writing entries [1..3] into
#   both Primary & Backup GPT tables (with IEEE CRC-32 + IOCTL_DISK_UPDATE_PROPERTIES) avoids both pitfalls 100%.

param(
    [Parameter(Mandatory=$false)]
    [int]$DiskNumber = -1,
    [string]$RepoRoot = (Split-Path -Parent $PSScriptRoot)
)

$ErrorActionPreference = "Stop"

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

    public static void AddGptPartitions(
        Stream diskStream,
        int sectorSize,
        Guid typeGuid,
        long[] byteOffsets,
        long[] byteSizes,
        string[] names)
    {
        // Read LBA 1 (Primary GPT Header)
        byte[] priHdr = new byte[sectorSize];
        diskStream.Seek(sectorSize, SeekOrigin.Begin);
        if (diskStream.Read(priHdr, 0, sectorSize) != sectorSize)
            throw new InvalidOperationException("Failed to read Primary GPT header at LBA 1.");

        string sig = Encoding.ASCII.GetString(priHdr, 0, 8);
        if (sig != "EFI PART")
            throw new InvalidOperationException("LBA 1 does not contain 'EFI PART' signature.");

        int hdrSize        = BitConverter.ToInt32(priHdr, 12);
        ulong myLba        = BitConverter.ToUInt64(priHdr, 24);
        ulong altLba       = BitConverter.ToUInt64(priHdr, 32);
        ulong firstUsable  = BitConverter.ToUInt64(priHdr, 40);
        ulong lastUsable   = BitConverter.ToUInt64(priHdr, 48);
        ulong partEntryLba = BitConverter.ToUInt64(priHdr, 72);
        uint numEntries    = BitConverter.ToUInt32(priHdr, 80);
        uint entrySize     = BitConverter.ToUInt32(priHdr, 84);

        if (entrySize < 128 || numEntries < 1 + byteOffsets.Length)
            throw new InvalidOperationException("Unexpected GPT entry size or count.");

        int arrayBytesRaw = checked((int)(numEntries * entrySize));
        int arrayBytesAligned = ((arrayBytesRaw + sectorSize - 1) / sectorSize) * sectorSize;
        byte[] entries = new byte[arrayBytesAligned];

        diskStream.Seek(checked((long)partEntryLba * sectorSize), SeekOrigin.Begin);
        if (diskStream.Read(entries, 0, arrayBytesAligned) != arrayBytesAligned)
            throw new InvalidOperationException("Failed to read Primary GPT partition entries.");

        // Note: .NET Guid.ToByteArray() ALREADY uses mixed-endian layout identical to UEFI GPT GUIDs!
        byte[] typeBytes = typeGuid.ToByteArray();

        // Find how many non-empty entries exist before appending (expect Partition 1 = EFI at slot 0, or MSR+EFI)
        int nextSlot = 0;
        for (int s = 0; s < (int)numEntries; s++)
        {
            int eOff = s * (int)entrySize;
            bool nonZero = false;
            for (int b = 0; b < 16; b++) { if (entries[eOff + b] != 0) { nonZero = true; break; } }
            if (nonZero) nextSlot = s + 1;
        }
        if (nextSlot + byteOffsets.Length > (int)numEntries)
            throw new InvalidOperationException("Not enough free GPT partition slots.");

        for (int i = 0; i < byteOffsets.Length; i++)
        {
            ulong firstLba = checked((ulong)(byteOffsets[i] / sectorSize));
            ulong countLba = checked((ulong)(byteSizes[i] / sectorSize));
            ulong lastLba  = firstLba + countLba - 1UL;
            if (firstLba < firstUsable || lastLba > lastUsable)
                throw new InvalidOperationException(
                    string.Format("Partition {0} LBA [{1}..{2}] outside usable GPT range [{3}..{4}].",
                        names[i], firstLba, lastLba, firstUsable, lastUsable));

            int off = (nextSlot + i) * (int)entrySize;
            Array.Clear(entries, off, (int)entrySize);
            Buffer.BlockCopy(typeBytes, 0, entries, off, 16);
            byte[] uniqBytes = Guid.NewGuid().ToByteArray();
            Buffer.BlockCopy(uniqBytes, 0, entries, off + 16, 16);
            Buffer.BlockCopy(BitConverter.GetBytes(firstLba), 0, entries, off + 32, 8);
            Buffer.BlockCopy(BitConverter.GetBytes(lastLba),  0, entries, off + 40, 8);
            Buffer.BlockCopy(BitConverter.GetBytes(0UL),      0, entries, off + 48, 8);

            byte[] nameBytes = Encoding.Unicode.GetBytes(names[i]);
            int copyLen = Math.Min(nameBytes.Length, 72);
            Buffer.BlockCopy(nameBytes, 0, entries, off + 56, copyLen);
        }

        uint entriesCrc = ComputeCrc32(entries, 0, arrayBytesRaw);

        // Update Primary GPT Header
        Buffer.BlockCopy(BitConverter.GetBytes(entriesCrc), 0, priHdr, 88, 4);
        Buffer.BlockCopy(BitConverter.GetBytes(0u),         0, priHdr, 16, 4);
        uint priHdrCrc = ComputeCrc32(priHdr, 0, hdrSize);
        Buffer.BlockCopy(BitConverter.GetBytes(priHdrCrc),  0, priHdr, 16, 4);

        // Read & update Backup GPT Header at altLba
        byte[] bakHdr = new byte[sectorSize];
        diskStream.Seek(checked((long)altLba * sectorSize), SeekOrigin.Begin);
        if (diskStream.Read(bakHdr, 0, sectorSize) != sectorSize)
            throw new InvalidOperationException("Failed to read Backup GPT header.");

        ulong bakEntryLba;
        if (Encoding.ASCII.GetString(bakHdr, 0, 8) == "EFI PART")
        {
            bakEntryLba = BitConverter.ToUInt64(bakHdr, 72);
        }
        else
        {
            Buffer.BlockCopy(priHdr, 0, bakHdr, 0, sectorSize);
            bakEntryLba = altLba - (ulong)(arrayBytesAligned / sectorSize);
            Buffer.BlockCopy(BitConverter.GetBytes(altLba),      0, bakHdr, 24, 8);
            Buffer.BlockCopy(BitConverter.GetBytes(myLba),       0, bakHdr, 32, 8);
            Buffer.BlockCopy(BitConverter.GetBytes(bakEntryLba), 0, bakHdr, 72, 8);
        }
        Buffer.BlockCopy(BitConverter.GetBytes(entriesCrc), 0, bakHdr, 88, 4);
        Buffer.BlockCopy(BitConverter.GetBytes(0u),         0, bakHdr, 16, 4);
        uint bakHdrCrc = ComputeCrc32(bakHdr, 0, hdrSize);
        Buffer.BlockCopy(BitConverter.GetBytes(bakHdrCrc),  0, bakHdr, 16, 4);

        // Write Primary Entries + Primary Header + Backup Entries + Backup Header
        diskStream.Seek(checked((long)partEntryLba * sectorSize), SeekOrigin.Begin);
        diskStream.Write(entries, 0, arrayBytesAligned);

        diskStream.Seek(checked((long)myLba * sectorSize), SeekOrigin.Begin);
        diskStream.Write(priHdr, 0, sectorSize);

        diskStream.Seek(checked((long)bakEntryLba * sectorSize), SeekOrigin.Begin);
        diskStream.Write(entries, 0, arrayBytesAligned);

        diskStream.Seek(checked((long)altLba * sectorSize), SeekOrigin.Begin);
        diskStream.Write(bakHdr, 0, sectorSize);

        diskStream.Flush();
    }
}
"@

if ($DiskNumber -eq -999) {
    # Unit-test mode hook (does not require admin or physical USB disk)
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
Write-Host ("  分区 3 (SystemOS)  : {0:N2} GiB (Cryptex1 dyld_shared_cache)" -f ($sysSizeAligned / 1GB))
Write-Host ("  分区 4 (AppOS)     : {0:N2} GiB (Cryptex1 Safari/App)" -f ($appSizeAligned / 1GB))
$confirm = Read-Host "确认清空该 U 盘所有数据并开始写入？输入 YES 继续"
if ($confirm -ne "YES") {
    Write-Host "已取消。"
    exit 0
}

# 3. Clean disk, initialize GPT, create ONLY Partition 1 (1 GiB FAT32 EFI) via Windows Storage API
Write-Host "`n[1/4] 正在初始化 GPT 分区表并制作 FAT32 EFI 引导分区..." -ForegroundColor Cyan
if ($disk.IsReadOnly) {
    Set-Disk -Number $DiskNumber -IsReadOnly $false
}
if ($disk.IsOffline) {
    Set-Disk -Number $DiskNumber -IsOffline $false
}
Clear-Disk -Number $DiskNumber -RemoveData -RemoveOEM -Confirm:$false
Initialize-Disk -Number $DiskNumber -PartitionStyle GPT

# Remove any default Windows MSR partition if Initialize-Disk created one on GPT, so Partition 1 is EFI cleanly
Get-Partition -DiskNumber $DiskNumber -ErrorAction SilentlyContinue | Where-Object { $_.GptType -eq "{e3c9e316-0b5c-4db8-817d-f92df00215ae}" } | Remove-Partition -Confirm:$false -ErrorAction SilentlyContinue

$pEfi = New-Partition -DiskNumber $DiskNumber -Size $efiSize -GptType "{ebd0a0a2-b9e5-4433-87c0-68b6b72699c7}" -AssignDriveLetter
Format-Volume -Partition $pEfi -FileSystem FAT32 -NewFileSystemLabel "L420XEFI" -Confirm:$false | Out-Null
$efiLetter = "$($pEfi.DriveLetter):"
Write-Host "  正在复制 EFI 引导文件与桌面运行时到 $efiLetter\EFI ..."
Copy-Item -Path $StageEfi -Destination "$efiLetter\" -Recurse -Force

# Convert Partition 1 to official EFI System Partition GUID and release drive letter
Remove-PartitionAccessPath -DiskNumber $DiskNumber -PartitionNumber $pEfi.PartitionNumber -AccessPath "$efiLetter\" -ErrorAction SilentlyContinue
Set-Partition -DiskNumber $DiskNumber -PartitionNumber $pEfi.PartitionNumber -GptType "{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}"

# Re-query Partition 1 exact offset + size
$pEfi = Get-Partition -DiskNumber $DiskNumber -PartitionNumber $pEfi.PartitionNumber
$p1End = [int64]$pEfi.Offset + [int64]$pEfi.Size
$osOffset  = [int64]([math]::Ceiling($p1End / [double]$MB) * $MB)
$sysOffset = $osOffset  + $osSizeAligned
$appOffset = $sysOffset + $sysSizeAligned

Write-Host ("  EFI 分区范围     : 0x{0:X} .. 0x{1:X}" -f $pEfi.Offset, $p1End)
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

$devPath = "\\.\PhysicalDrive$DiskNumber"
$diskStream = New-Object System.IO.FileStream($devPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::ReadWrite)
try {
    Write-Host "`n[2/4] 正在向未分配扇区高速写入 3 个 macOS 27.3 APFS 容器镜像..." -ForegroundColor Cyan
    Write-RawImage -DiskStream $diskStream -TargetOffset $osOffset  -PartSize $osSizeAligned  -SourceFile $osFile  -Label "OS (Root)"
    Write-RawImage -DiskStream $diskStream -TargetOffset $sysOffset -PartSize $sysSizeAligned -SourceFile $sysFile -Label "SystemOS (Cryptex)"
    Write-RawImage -DiskStream $diskStream -TargetOffset $appOffset -PartSize $appSizeAligned -SourceFile $appFile -Label "AppOS (Safari)"

    Write-Host "`n[3/4] 正在写入主/备 GPT 分区表项 (Apple_APFS GUID)..." -ForegroundColor Cyan
    $apfsTypeGuid = [Guid]"7c3457ef-0000-11aa-aa11-00306543ecac"
    [L420xGptHelper]::AddGptPartitions(
        $diskStream,
        $sectorSize,
        $apfsTypeGuid,
        [long[]]@($osOffset, $sysOffset, $appOffset),
        [long[]]@($osSizeAligned, $sysSizeAligned, $appSizeAligned),
        [string[]]@("macOS-OS", "macOS-SystemOS", "macOS-App")
    )
    [L420xGptHelper]::UpdateDiskProperties($diskStream)

    Write-Host "`n[4/4] 正在回读校验 3 个 APFS 容器超级块 (NXSB)..." -ForegroundColor Cyan
    $chk = New-Object byte[] 4096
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
Write-Host "请安全弹出 U 盘，插到华为擎云 L420x 上（同时插上无线键鼠接收器）开机：" -ForegroundColor Green
Write-Host "  - 启动菜单将显示 GUI 界面：Boot macOS 27.3 Desktop (arm64e, L420x)" -ForegroundColor Green
Write-Host "  - 预置管理员账户：icy    密码：1 （已开启自动登录并跳过设置向导）" -ForegroundColor Green
Write-Host "========================================================" -ForegroundColor Green
