#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Download and decode macOS 27.3 (26C5035r) OS, SystemOS, and App APFS container slices
for L420x USB 3.0 boot disk using UniXNU's parallel HTTP-Range IPSW fetcher and UDIF decoder.

Runs on Linux / WSL2 Debian (uses /opt/unixnu-linux/bin/lzfse when LZFSE chunks are present).
Unwraps any inner GPT inside a UDIF disk image so every output .apfs file starts with an
Apple APFS container superblock ('NXSB' at offset +0x20), ready to write directly into a
GPT Apple_APFS partition (7C3457EF-0000-11AA-AA11-00306543ECAC).
"""
import argparse
import hashlib
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import tarfile
import tomllib
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
UNIXNU_ROOT = REPO_ROOT / "UniXNU"
sys.path.insert(0, str(UNIXNU_ROOT / "scripts"))

from unixnu import udif  # noqa: E402
from unixnu.ipsw import Ipsw  # noqa: E402

APPLE_APFS_GUID_LE = bytes.fromhex("ef57347c0000aa11aa1100306543ecac")
COMPONENTS = [
    ("App", "Cryptex1,AppOS", "app_image_sha256", "app_volume_uuid"),
    ("SystemOS", "Cryptex1,SystemOS", "systemos_image_sha256", "systemos_volume_uuid"),
    ("OS", "OS", "os_image_sha256", "os_volume_uuid"),
]


class SimpleCtx:
    def __init__(self, profile: dict, out_root: Path):
        self.board = profile
        self.out_root = out_root

    def option_text(self, *_):
        return os.environ.get("UNIXNU_IPSW")


def ensure_lzfse_on_path():
    opt_bin = Path("/opt/unixnu-linux/bin")
    if (opt_bin / "lzfse").is_file():
        os.environ["PATH"] = f"{opt_bin}:{os.environ.get('PATH', '')}"


def ensure_linux_ipsw_tool() -> str:
    found = shutil.which("ipsw")
    if found:
        return found
    cache_bin = Path.home() / ".cache/l420x-tools/ipsw"
    if cache_bin.is_file() and os.access(cache_bin, os.X_OK):
        return str(cache_bin)
    arch = "arm64" if platform.machine() in ("aarch64", "arm64") else "x86_64"
    print(f"  [tool] Downloading blacktop/ipsw (linux_{arch}) for AEA decryption...")
    api_url = "https://api.github.com/repos/blacktop/ipsw/releases/latest"
    req = urllib.request.Request(api_url, headers={"User-Agent": "l420x-macos"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        rel = json.loads(resp.read().decode())
    asset_url = None
    for asset in rel.get("assets", []):
        name = asset.get("name", "")
        if name.startswith("ipsw_") and f"linux_{arch}.tar.gz" in name and "extras" not in name:
            asset_url = asset["browser_download_url"]
            break
    if not asset_url:
        raise SystemExit(f"Could not find blacktop/ipsw linux_{arch}.tar.gz release asset")
    cache_bin.parent.mkdir(parents=True, exist_ok=True)
    tgz = cache_bin.parent / "ipsw.tar.gz"
    urllib.request.urlretrieve(asset_url, tgz)
    with tarfile.open(tgz, "r:gz") as tf:
        member = next(m for m in tf.getmembers() if Path(m.name).name == "ipsw")
        with tf.extractfile(member) as src, cache_bin.open("wb") as dst:
            shutil.copyfileobj(src, dst)
    cache_bin.chmod(0o755)
    tgz.unlink(missing_ok=True)
    return str(cache_bin)


def obtain_plain_dmg(ipsw: Ipsw, comp: str) -> Path:
    if platform.system() == "Darwin":
        return ipsw.disk_image(comp)
    extracted = ipsw.extract(comp)
    if extracted.suffix != ".aea":
        return extracted
    plain = extracted.with_suffix("")
    if plain.is_file() and plain.stat().st_size > 0:
        return plain
    ipsw_bin = ensure_linux_ipsw_tool()
    tmp_dir = extracted.parent / f".aea-{plain.name}"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    print(f"  [aea] Decrypting {extracted.name} with {ipsw_bin} ...")
    subprocess.run([ipsw_bin, "fw", "aea", str(extracted), "--output", str(tmp_dir)], check=True)
    produced = tmp_dir / plain.name
    if not produced.is_file():
        candidates = list(tmp_dir.glob("*.dmg"))
        if len(candidates) != 1:
            raise SystemExit(f"ipsw fw aea did not produce {plain.name} in {tmp_dir}")
        produced = candidates[0]
    produced.replace(plain)
    shutil.rmtree(tmp_dir, ignore_errors=True)
    return plain


def find_apfs_slice(raw_path: Path) -> tuple[int, int]:
    """Return (byte_offset, byte_length) of the NXSB APFS container inside raw_path."""
    size = raw_path.stat().st_size
    with raw_path.open("rb") as f:
        head = f.read(65536)
        if len(head) >= 4096 and head[32:36] == b"NXSB":
            return 0, size
        # Check for inner GPT header at LBA 1 (offset 512) or 4K LBA 1 (offset 4096)
        for sector_size in (512, 4096):
            if len(head) < sector_size * 2 + 92:
                continue
            gpt = head[sector_size:sector_size + 92]
            if gpt[:8] != b"EFI PART":
                continue
            part_lba, num_parts, entry_size = struct.unpack_from("<QII", gpt, 72)
            f.seek(part_lba * sector_size)
            table = f.read(num_parts * entry_size)
            apfs_parts = []
            for idx in range(num_parts):
                entry = table[idx * entry_size:(idx + 1) * entry_size]
                if entry[:16] == APPLE_APFS_GUID_LE:
                    first_lba, last_lba = struct.unpack_from("<QQ", entry, 32)
                    apfs_parts.append((first_lba * sector_size, (last_lba - first_lba + 1) * sector_size))
            if len(apfs_parts) != 1:
                raise SystemExit(f"{raw_path}: expected 1 inner Apple_APFS partition, found {len(apfs_parts)}")
            off, length = apfs_parts[0]
            f.seek(off + 32)
            if f.read(4) != b"NXSB":
                raise SystemExit(f"{raw_path}: inner Apple_APFS partition at {off:#x} has no NXSB magic")
            return off, length
    raise SystemExit(f"{raw_path}: neither bare NXSB container nor GPT with Apple_APFS found")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "usb_images",
                        help="Output directory for decoded .apfs partition images")
    parser.add_argument("--cache", type=Path, default=UNIXNU_ROOT / "out",
                        help="Cache directory for IPSW range downloads")
    parser.add_argument("--info-only", action="store_true",
                        help="Query remote IPSW manifest and print component sizes without downloading")
    args = parser.parse_args()

    ensure_lzfse_on_path()
    profile_path = UNIXNU_ROOT / "profiles/os/macos-27.3-26C5035r/profile.toml"
    profile = tomllib.loads(profile_path.read_text())
    ctx = SimpleCtx(profile, args.cache.resolve())
    ipsw = Ipsw(ctx)

    if args.info_only:
        total_comp = 0
        total_uncomp = 0
        for short, comp, sha_key, uuid_key in COMPONENTS:
            member, uncomp, comp_sz = ipsw.info(comp)
            total_comp += comp_sz
            total_uncomp += uncomp
            print(f"  {short:8s} ({comp:18s}): {member} | compressed={comp_sz / (1<<30):.2f} GiB | file={uncomp / (1<<30):.2f} GiB | uuid={profile['root'][uuid_key]}")
        print(f"Total download ~{total_comp / (1<<30):.2f} GiB -> unpacked ~{total_uncomp / (1<<30):.2f} GiB")
        return

    out_dir = args.out.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_out = []

    for short, comp, sha_key, uuid_key in COMPONENTS:
        expected_sha = profile["root"][sha_key]
        expected_uuid = profile["root"][uuid_key]
        apfs_out = out_dir / f"{short}.apfs"
        meta_out = out_dir / f"{short}.apfs.json"

        if apfs_out.is_file() and meta_out.is_file():
            saved = json.loads(meta_out.read_text())
            if saved.get("raw_disk_sha256") == expected_sha and saved.get("apfs_bytes") == apfs_out.stat().st_size:
                print(f"[skip] {apfs_out.name} already verified ({apfs_out.stat().st_size / (1<<30):.2f} GiB, uuid={expected_uuid})")
                manifest_out.append(saved)
                continue

        print(f"\n=== [1/2] Fetching & decrypting {short} ({comp}) from IPSW ===")
        dmg_path = obtain_plain_dmg(ipsw, comp)
        print(f"=== [2/2] Decoding UDIF -> raw disk & verifying SHA-256 ({dmg_path.name}) ===")
        img = udif.Image(dmg_path)
        raw_tmp = out_dir / f"{short}.raw.tmp"
        digest = hashlib.sha256()
        written = 0
        with raw_tmp.open("wb") as out_f:
            for block in img.blocks():
                digest.update(block)
                out_f.write(block)
                written += len(block)
                if (written & ((128 << 20) - 1)) == 0:
                    print(f"  decoded {written / (1<<30):.2f} / {img.size / (1<<30):.2f} GiB...", flush=True)
        if written != img.size:
            raise SystemExit(f"{short}: decoded {written} bytes, expected {img.size}")
        actual_sha = digest.hexdigest()
        if actual_sha != expected_sha:
            raise SystemExit(f"{short}: SHA-256 mismatch! got {actual_sha}, expected {expected_sha}")
        print(f"  SHA-256 verified: {actual_sha}")

        slice_off, slice_len = find_apfs_slice(raw_tmp)
        if slice_off == 0 and slice_len == written:
            raw_tmp.replace(apfs_out)
        else:
            print(f"  Extracting inner Apple_APFS slice (offset={slice_off:#x}, len={slice_len / (1<<30):.2f} GiB)...")
            apfs_tmp = out_dir / f"{short}.apfs.tmp"
            with raw_tmp.open("rb") as src, apfs_tmp.open("wb") as dst:
                src.seek(slice_off)
                rem = slice_len
                while rem > 0:
                    chunk = src.read(min(8 << 20, rem))
                    if not chunk:
                        raise SystemExit("Unexpected EOF extracting APFS slice")
                    dst.write(chunk)
                    rem -= len(chunk)
            raw_tmp.unlink(missing_ok=True)
            apfs_tmp.replace(apfs_out)

        rec = {
            "name": short,
            "component": comp,
            "file": apfs_out.name,
            "apfs_bytes": slice_len,
            "raw_disk_sha256": actual_sha,
            "volume_uuid": expected_uuid,
        }
        meta_out.write_text(json.dumps(rec, indent=2) + "\n")
        manifest_out.append(rec)
        print(f"[done] {apfs_out} ({slice_len} bytes, {slice_len / (1<<30):.2f} GiB)")

    (out_dir / "manifest.json").write_text(json.dumps(manifest_out, indent=2) + "\n")
    print("\nALL 3 APFS SYSTEM IMAGES READY IN:", out_dir)


if __name__ == "__main__":
    main()
