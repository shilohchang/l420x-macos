#!/usr/bin/env bash
set -euo pipefail

UNIXNU_ROOT=/mnt/d/dev/l420x-macos/UniXNU
KIRIN_ROOT=/mnt/d/l420x-windows-drivers
OUT_BASE="$UNIXNU_ROOT/out/l420x/macos-27.3-26C5035r/l420x_macos"
EDK2=$(readlink -f "$OUT_BASE/tree/refer/edk2")
BUILD_DIR="$OUT_BASE/kirin-efi-build"
STAGE=/mnt/d/dev/l420x-macos/usb_stage/EFI/UniXNU/Drivers

mkdir -p "$BUILD_DIR/Build/Conf" "$STAGE"
export WORKSPACE="$BUILD_DIR"
export PACKAGES_PATH="$KIRIN_ROOT:$EDK2"
export EDK_TOOLS_PATH="$EDK2/BaseTools"
export CONF_PATH="$BUILD_DIR/Build/Conf"
export PYTHON_COMMAND=python3
export PATH="$EDK_TOOLS_PATH/BinWrappers/PosixLike:$EDK_TOOLS_PATH/Source/C/bin:$PATH"
CLANG=$(command -v clang)
export CLANG_BIN="$(dirname "$CLANG")/"

for f in target tools_def build_rule; do
  if [ ! -f "$CONF_PATH/$f.txt" ] || [ "$EDK_TOOLS_PATH/Conf/$f.template" -nt "$CONF_PATH/$f.txt" ]; then
    cp "$EDK_TOOLS_PATH/Conf/$f.template" "$CONF_PATH/$f.txt"
  fi
done

echo "== Building KirinGopPin.efi and KirinEbsGuard.efi =="
build -p uefi/Kirin.dsc -m uefi/KirinGopPin/KirinGopPin.inf -a AARCH64 -b RELEASE -t CLANGPDB -n "$(nproc)"
build -p uefi/Kirin.dsc -m uefi/KirinEbsGuard/KirinEbsGuard.inf -a AARCH64 -b RELEASE -t CLANGPDB -n "$(nproc)"

GOP_EFI=$(find "$BUILD_DIR/Build" -name "KirinGopPin.efi" | head -n 1)
EBS_EFI=$(find "$BUILD_DIR/Build" -name "KirinEbsGuard.efi" | head -n 1)
cp "$GOP_EFI" "$STAGE/KirinGopPin.efi"
cp "$EBS_EFI" "$STAGE/KirinEbsGuard.efi"
ls -lh "$STAGE"
