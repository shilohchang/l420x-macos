#!/usr/bin/env bash
set -euo pipefail

UNIXNU_ROOT=/mnt/d/dev/l420x-macos/UniXNU
OUT_BASE="$UNIXNU_ROOT/out/l420x/macos-27.3-26C5035r/l420x_macos"
TREE="$OUT_BASE/tree"
PKG_OUT="$OUT_BASE/package/Build/Out/AARCH64-DEBUG"
EDK2=$(readlink -f "$TREE/refer/edk2")
BUILD_DIR="$OUT_BASE/darwinboot-build"
STAGE=/mnt/d/dev/l420x-macos/usb_stage

mkdir -p "$BUILD_DIR/Build/Conf"
export WORKSPACE="$BUILD_DIR"
export PACKAGES_PATH="$UNIXNU_ROOT/drivers/DarwinBoot:$UNIXNU_ROOT/package:$EDK2"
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

echo "== Building DarwinBoot.efi =="
build -p DarwinBootPkg/DarwinBoot.dsc -a AARCH64 -b DEBUG -t CLANGPDB -n "$(nproc)"

DARWIN_EFI=$(find "$BUILD_DIR/Build" -name "DarwinBoot.efi" | head -n 1)
echo "== Built: $DARWIN_EFI =="

mkdir -p "$STAGE/EFI/BOOT" "$STAGE/EFI/UniXNU/Drivers" "$STAGE/EFI/UniXNU/Payloads"
cp "$PKG_OUT/UniXNU.efi" "$STAGE/EFI/BOOT/BOOTAA64.EFI"
cp "$DARWIN_EFI" "$STAGE/EFI/UniXNU/Drivers/DarwinBoot.efi"
cp "$PKG_OUT/HelloPayload.efi" "$STAGE/EFI/UniXNU/Payloads/HelloPayload.efi"

echo "== Building L420x Hardware DTB and ADT =="
cd "$UNIXNU_ROOT"
dtc -I dts -O dtb -i ../UniXNU-kirin9000c-common/dts \
  -o /tmp/l420x.dtb ../UniXNU-l420x/dts/l420x.dts

python3 scripts/make-adt.py \
  --dtb /tmp/l420x.dtb \
  --os-profile profiles/os/macos-27.3-26C5035r/profile.toml \
  --board ../UniXNU-l420x/board.toml \
  --unique-chip-id 00000001 \
  --output "$STAGE/EFI/UniXNU/Payloads/kernel.macho.adt"

echo "== USB Stage Ready: $STAGE =="
find "$STAGE" -type f -exec ls -lh {} +
