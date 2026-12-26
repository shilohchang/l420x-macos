# UniXNU-kirin9000c-common

Shared SoC support for **HiSilicon Kirin 9000C** under UniXNU.

## Verified Hardware Facts (from Huawei Qingyun L420x)
- **CPUs**: 12 logical cores (4x Cortex-A510 E-cluster + 3x2 SMT Taishan V120 mid + 1x2 SMT Taishan V120 big), all PSCI (`smc`).
- **Page Granule**: All 12 cores report `ID_AA64MMFR0_EL1.TGran16 = 0x1` (native 16 KiB page support).
- **PAC (`arm64e`)**: All 12 cores report non-zero `ID_AA64ISAR1_EL1.APA` (5/4) and `GPA` (1).
- **Interrupt Controller**: ARM GICv3 (`GICD = 0xFF000000`, `GICR = 0xFF040000`, stride `0x20000`).
- **Generic Timer**: `1,920,000 Hz` (1.92 MHz), PPI 13/14/11/10.
- **USB**: Synopsys DWC3 xHCI at `0xEFC00000` (SPI 140).
