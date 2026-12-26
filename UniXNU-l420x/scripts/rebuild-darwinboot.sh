#!/usr/bin/env bash
set -euo pipefail
UNIXNU_ROOT=/mnt/d/dev/l420x-macos/UniXNU
OUT_BASE="$UNIXNU_ROOT/out/l420x/macos-27.3-26C5035r/l420x_macos"
EDK2=$(readlink -f "$OUT_BASE/tree/refer/edk2")
BUILD_DIR="$OUT_BASE/darwinboot-build"
export WORKSPACE="$BUILD_DIR"
export PACKAGES_PATH="$UNIXNU_ROOT/drivers/DarwinBoot:$UNIXNU_ROOT/package:$EDK2"
export EDK_TOOLS_PATH="$EDK2/BaseTools"
export CONF_PATH="$BUILD_DIR/Build/Conf"
export PYTHON_COMMAND=python3
export PATH="$EDK_TOOLS_PATH/BinWrappers/PosixLike:$EDK_TOOLS_PATH/Source/C/bin:$PATH"
CLANG=$(command -v clang)
export CLANG_BIN="$(dirname "$CLANG")/"
build -p DarwinBootPkg/DarwinBoot.dsc -a AARCH64 -b DEBUG -t CLANGPDB -n "$(nproc)"
DARWIN_EFI=$(find "$BUILD_DIR/Build" -name "DarwinBoot.efi" | head -n 1)
cp "$DARWIN_EFI" /mnt/d/dev/l420x-macos/usb_stage/EFI/UniXNU/Drivers/DarwinBoot.efi
ls -lh /mnt/d/dev/l420x-macos/usb_stage/EFI/UniXNU/Drivers/DarwinBoot.efi
