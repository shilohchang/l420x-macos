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

Add-Type -TypeDefinition @"
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

public static class L420xEfiMountHelper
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
        uint[] t = new uint[256];
        for (uint i = 0; i < 256; i++)
        {
            uint c = i;
            for (int k = 0; k < 8; k++)
                c = ((c & 1) != 0) ? (0xEDB88320u ^ (c >> 1)) : (c >> 1);
            t[i] = c;
        }
        return t;
    }

    private static uint Crc32(byte[] data, int off, int len)
    {
        uint crc = 0xFFFFFFFFu;
        for (int i = 0; i < len; i++)
            crc = CrcTable[(crc ^ data[off + i]) & 0xFF] ^ (crc >> 8);
        return crc ^ 0xFFFFFFFFu;
    }

    public static void SetPart1TypeGuid(int diskNum, int sectorSize, Guid newType)
    {
        string dev = @"\\.\PhysicalDrive" + diskNum;
        using (FileStream fs = new FileStream(dev, FileMode.Open, FileAccess.ReadWrite, FileShare.ReadWrite))
        {
            byte[] priHdr = new byte[sectorSize];
            fs.Seek(sectorSize, SeekOrigin.Begin);
            if (fs.Read(priHdr, 0, sectorSize) != sectorSize || Encoding.ASCII.GetString(priHdr, 0, 8) != "EFI PART")
                throw new InvalidOperationException("Not a valid GPT disk.");

            int hdrSize        = BitConverter.ToInt32(priHdr, 12);
            ulong myLba        = BitConverter.ToUInt64(priHdr, 24);
            ulong altLba       = BitConverter.ToUInt64(priHdr, 32);
            ulong partEntryLba = BitConverter.ToUInt64(priHdr, 72);
            uint numEntries    = BitConverter.ToUInt32(priHdr, 80);
            uint entrySize     = BitConverter.ToUInt32(priHdr, 84);

            int rawBytes = checked((int)(numEntries * entrySize));
            int alignedBytes = ((rawBytes + sectorSize - 1) / sectorSize) * sectorSize;
            byte[] entries = new byte[alignedBytes];

            fs.Seek(checked((long)partEntryLba * sectorSize), SeekOrigin.Begin);
            if (fs.Read(entries, 0, alignedBytes) != alignedBytes)
                throw new InvalidOperationException("Failed reading GPT entries.");

            Buffer.BlockCopy(newType.ToByteArray(), 0, entries, 0, 16);
            uint entriesCrc = Crc32(entries, 0, rawBytes);

            Buffer.BlockCopy(BitConverter.GetBytes(entriesCrc), 0, priHdr, 88, 4);
            Buffer.BlockCopy(BitConverter.GetBytes(0u),         0, priHdr, 16, 4);
            Buffer.BlockCopy(BitConverter.GetBytes(Crc32(priHdr, 0, hdrSize)), 0, priHdr, 16, 4);

            byte[] bakHdr = new byte[sectorSize];
            fs.Seek(checked((long)altLba * sectorSize), SeekOrigin.Begin);
            fs.Read(bakHdr, 0, sectorSize);
            ulong bakEntryLba = BitConverter.ToUInt64(bakHdr, 72);
            Buffer.BlockCopy(BitConverter.GetBytes(entriesCrc), 0, bakHdr, 88, 4);
            Buffer.BlockCopy(BitConverter.GetBytes(0u),         0, bakHdr, 16, 4);
            Buffer.BlockCopy(BitConverter.GetBytes(Crc32(bakHdr, 0, hdrSize)), 0, bakHdr, 16, 4);

            fs.Seek(checked((long)partEntryLba * sectorSize), SeekOrigin.Begin);
            fs.Write(entries, 0, alignedBytes);
            fs.Seek(checked((long)myLba * sectorSize), SeekOrigin.Begin);
            fs.Write(priHdr, 0, sectorSize);
            fs.Seek(checked((long)bakEntryLba * sectorSize), SeekOrigin.Begin);
            fs.Write(entries, 0, alignedBytes);
            fs.Seek(checked((long)altLba * sectorSize), SeekOrigin.Begin);
            fs.Write(bakHdr, 0, sectorSize);
            fs.Flush();

            uint ret;
            DeviceIoControl(fs.SafeFileHandle, IOCTL_DISK_UPDATE_PROPERTIES, IntPtr.Zero, 0, IntPtr.Zero, 0, out ret, IntPtr.Zero);
        }
    }
}
"@

if ($DiskNumber -eq -999) {
    return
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
$sectorSize = [int]$disk.LogicalSectorSize

$espGuid   = [Guid]"c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
$basicGuid = [Guid]"ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
$flippedToBasic = $false

try {
    $pEfi = Get-Partition -DiskNumber $DiskNumber -PartitionNumber 1
    $hadLetter = [bool]$pEfi.DriveLetter
    if (-not $hadLetter) {
        Add-PartitionAccessPath -DiskNumber $DiskNumber -PartitionNumber 1 -AssignDriveLetter -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 500
        $pEfi = Get-Partition -DiskNumber $DiskNumber -PartitionNumber 1
    }
    if (-not $pEfi.DriveLetter) {
        # Removable USB ESPs on Windows 10/11 need temporary Basic Data GUID to mount a drive letter
        [L420xEfiMountHelper]::SetPart1TypeGuid($DiskNumber, $sectorSize, $basicGuid)
        $flippedToBasic = $true
        Update-Disk -Number $DiskNumber -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 700
        $pEfi = Get-Partition -DiskNumber $DiskNumber -PartitionNumber 1
        if (-not $pEfi.DriveLetter) {
            Add-PartitionAccessPath -DiskNumber $DiskNumber -PartitionNumber 1 -AssignDriveLetter
            Start-Sleep -Milliseconds 500
            $pEfi = Get-Partition -DiskNumber $DiskNumber -PartitionNumber 1
        }
    }

    if (-not $pEfi.DriveLetter) {
        throw "无法为 EFI 分区分配临时盘符，请重新拔插一次 U 盘后再试！"
    }

    $efiRoot = "$($pEfi.DriveLetter):\"
    try {
        Write-Host "正在同步最新 EFI 与内核文件到 ${efiRoot}EFI ...（不改动任何 APFS 系统分区）" -ForegroundColor Cyan
        Copy-Item -Path $StageEfi -Destination $efiRoot -Recurse -Force
        Write-Host "EFI 内核与配置复制完成！" -ForegroundColor Green
    } finally {
        if (-not $hadLetter) {
            Remove-PartitionAccessPath -DiskNumber $DiskNumber -PartitionNumber 1 -AccessPath $efiRoot -ErrorAction SilentlyContinue
        }
    }
} finally {
    if ($flippedToBasic) {
        [L420xEfiMountHelper]::SetPart1TypeGuid($DiskNumber, $sectorSize, $espGuid)
        Update-Disk -Number $DiskNumber -ErrorAction SilentlyContinue
    }
}

Write-Host "`n已秒级更新 U 盘 EFI 内核与配置，现在可以直接插回 L420x 开机测试进入 macOS 27.3 桌面！" -ForegroundColor Green
