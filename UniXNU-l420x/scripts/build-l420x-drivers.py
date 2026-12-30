#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build arm64e macOS 27.3 (26C5035r) L420x driver archive:
GopFramebuffer + AppleKeyStoreState + SoftwareAES + KirinXhci (AppleUSBXHCI).

Produces build/native-legacy-display/libNativeLegacyDisplay.late.a and build-report.json
consumed by build-xnu-4k-baseline.sh when CONFIG_XNU_NATIVE_LEGACY_DISPLAY=y.
"""
import argparse
import hashlib
import json
import os
import shutil
import struct
import subprocess
from pathlib import Path

DEVICE_DEFAULT = Path(__file__).resolve().parents[1]


def require(cond, msg):
    if not cond:
        raise SystemExit(f'FATAL: {msg}')


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(cmd, **kw):
    res = subprocess.run([str(x) for x in cmd], text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
    if res.returncode != 0:
        raise SystemExit(f'Command failed ({res.returncode}): {cmd}\n{res.stdout[-5000:]}')
    return res.stdout


def globalize_macho_symbol(obj_path: Path, sym_name: str):
    """Set N_EXT on a Mach-O 64-bit relocatable object symbol and update LC_DYSYMTAB + relocs."""
    data = bytearray(obj_path.read_bytes())
    magic, _, _, _, ncmds, _, _, _ = struct.unpack_from('<8I', data, 0)
    require(magic == 0xfeedfacf, f'Not 64-bit Mach-O: {obj_path}')
    off = 32
    symtab_off = dysymtab_off = None
    sections = []
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from('<II', data, off)
        if cmd == 0x19:
            nsects = struct.unpack_from('<I', data, off + 64)[0]
            sect_off = off + 72
            for _ in range(nsects):
                reloff, nreloc = struct.unpack_from('<II', data, sect_off + 56)
                sections.append((reloff, nreloc))
                sect_off += 80
        elif cmd == 0x02:
            symtab_off = off
        elif cmd == 0x0b:
            dysymtab_off = off
        off += cmdsize
    require(symtab_off is not None, f'No LC_SYMTAB in {obj_path}')
    symoff, nsyms, stroff, strsize = struct.unpack_from('<4I', data, symtab_off + 8)
    target_idx = None
    for i in range(nsyms):
        n_strx, n_type, _, _, _ = struct.unpack_from('<IBBHQ', data, symoff + i * 16)
        end = data.find(b'\0', stroff + n_strx, stroff + strsize)
        name = data[stroff + n_strx:end].decode('ascii', 'replace')
        if name == sym_name:
            target_idx = i
            data[symoff + i * 16 + 4] = n_type | 0x01
            break
    require(target_idx is not None, f'Symbol {sym_name} not found in {obj_path}')
    if dysymtab_off is not None:
        ilocalsym, nlocalsym, iextdefsym, nextdefsym = struct.unpack_from('<4I', data, dysymtab_off + 8)
        if ilocalsym <= target_idx < ilocalsym + nlocalsym and iextdefsym == ilocalsym + nlocalsym:
            swap_idx = ilocalsym + nlocalsym - 1
            if target_idx != swap_idx:
                a_off = symoff + target_idx * 16
                b_off = symoff + swap_idx * 16
                tmp = bytes(data[a_off:a_off + 16])
                data[a_off:a_off + 16] = data[b_off:b_off + 16]
                data[b_off:b_off + 16] = tmp
                for reloff, nreloc in sections:
                    for r in range(nreloc):
                        ro = reloff + r * 8
                        _, info = struct.unpack_from('<II', data, ro)
                        if (info >> 27) & 1:
                            snum = info & 0xffffff
                            if snum == target_idx:
                                struct.pack_into('<I', data, ro + 4, (info & ~0xffffff) | swap_idx)
                            elif snum == swap_idx:
                                struct.pack_into('<I', data, ro + 4, (info & ~0xffffff) | target_idx)
            struct.pack_into('<4I', data, dysymtab_off + 8, ilocalsym, nlocalsym - 1, iextdefsym - 1, nextdefsym + 1)
    obj_path.write_bytes(data)


def make_late(objcopy: str, src_o: Path, late_o: Path, src_filename: str):
    run([objcopy, '--remove-section=__DATA,__mod_init_func', str(src_o), str(late_o)])
    globalize_macho_symbol(late_o, f'__GLOBAL__sub_I_{src_filename}')


def discriminator(name: str) -> int:
    mask = (1 << 64) - 1
    rotl = lambda x, b: ((x << b) | (x >> (64 - b))) & mask  # noqa: E731
    key = bytes([0xb5, 0xd4, 0xc9, 0xeb, 0x79, 0x10, 0x4a, 0x79, 0x6f, 0xec, 0x8b, 0x1b, 0x42, 0x87, 0x81, 0xd4])
    k0, k1 = struct.unpack('<2Q', key)
    v = [0x736f6d6570736575 ^ k0, 0x646f72616e646f6d ^ k1, 0x6c7967656e657261 ^ k0, 0x7465646279746573 ^ k1]

    def rounds(n):
        for _ in range(n):
            v[0] = (v[0] + v[1]) & mask; v[1] = rotl(v[1], 13) ^ v[0]; v[0] = rotl(v[0], 32)
            v[2] = (v[2] + v[3]) & mask; v[3] = rotl(v[3], 16) ^ v[2]
            v[0] = (v[0] + v[3]) & mask; v[3] = rotl(v[3], 21) ^ v[0]
            v[2] = (v[2] + v[1]) & mask; v[1] = rotl(v[1], 17) ^ v[2]; v[2] = rotl(v[2], 32)

    data = name.encode()
    full = len(data) & ~7
    for i in range(0, full, 8):
        m = struct.unpack_from('<Q', data, i)[0]
        v[3] ^= m; rounds(2); v[0] ^= m
    b = (len(data) << 56) & mask
    for i, c in enumerate(data[full:]):
        b |= c << (8 * i)
    v[3] ^= b; rounds(2); v[0] ^= b; v[2] ^= 0xff; rounds(4)
    return (v[0] ^ v[1] ^ v[2] ^ v[3]) % 0xffff + 1


def macho(data: bytes):
    magic, cpu, _, _, count = struct.unpack_from('<5I', data)
    require(magic == 0xfeedfacf and cpu == 0x100000c, 'arm64 Mach-O object expected')
    commands, segments, offset = [], [], 32
    for _ in range(count):
        command, size = struct.unpack_from('<2I', data, offset)
        commands.append((command, offset, size))
        if command == 0x19:
            nsects = struct.unpack_from('<I', data, offset + 64)[0]
            sections = []
            for i in range(nsects):
                at = offset + 72 + 80 * i
                va, length, fileoff = struct.unpack_from('<QQI', data, at + 32)
                sections.append({'name': data[at:at + 16].rstrip(b'\0').decode(),
                                 'va': va, 'size': length, 'fileoff': fileoff, 'command_offset': at})
            segments.append({'sections': sections})
        offset += size
    return {'commands': commands, 'segments': segments}


def object_symbols(data: bytes):
    st = next(p for c, p, _ in macho(data)['commands'] if c == 2)
    sy, count, strings, _ = struct.unpack_from('<4I', data, st + 8)
    found = []
    for i in range(count):
        ix, kind, _, _, va = struct.unpack_from('<IBBHQ', data, sy + i * 16)
        found.append((data[strings + ix:data.index(b'\0', strings + ix)].decode(), va, kind))
    return found


def object_vtable(data: bytes, found, name: str, count: int):
    va = next(v for n, v, _ in found if n == name)
    entries = {}
    for segment in macho(data)['segments']:
        for sec in segment['sections']:
            if sec['va'] <= va < sec['va'] + sec['size']:
                ro, rc = struct.unpack_from('<2I', data, sec['command_offset'] + 56)
                for i in range(rc):
                    offset, bits = struct.unpack_from('<2I', data, ro + i * 8)
                    if (bits >> 27) & 1 and ((bits >> 25) & 3) == 3 and (bits >> 28) == 11:
                        entries[sec['va'] + offset] = (found[bits & 0xffffff][0],
                                                       struct.unpack_from('<Q', data, sec['fileoff'] + offset)[0])
    return [entries.get(va + 16 + i * 8) for i in range(count)]


def find_objcopy() -> str:
    for cand in (
        shutil.which('llvm-objcopy'),
        '/opt/homebrew/opt/llvm/bin/llvm-objcopy',
        '/usr/local/opt/llvm/bin/llvm-objcopy',
        '/opt/unixnu-linux/llvm/bin/llvm-objcopy',
    ):
        if cand and Path(cand).is_file():
            return cand
    raise SystemExit('FATAL: llvm-objcopy not found')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tree', type=Path, default=Path.cwd())
    parser.add_argument('--device', type=Path, default=Path(os.environ.get('UNIXNU_DEVICE', str(DEVICE_DEFAULT))))
    args = parser.parse_args()

    tree = args.tree.resolve()
    device = args.device.resolve()
    pkg = device / 'package'
    out = tree / 'build/native-legacy-display'
    out.mkdir(parents=True, exist_ok=True)

    objcopy = find_objcopy()
    recipe_path = tree / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/iokit/DEVELOPMENT/IOPlatformExpert.cpo.json'
    rec = json.loads(recipe_path.read_text().strip().rstrip(','))

    clang_bin = rec['arguments'][0]
    asm_base = [clang_bin]
    for idx, tok in enumerate(rec['arguments']):
        if tok in ('-target', '-isysroot', '-arch') and idx + 1 < len(rec['arguments']):
            asm_base += [tok, rec['arguments'][idx + 1]]
        elif tok.startswith('--target='):
            asm_base.append(tok)

    def compile_cpp(src: Path, dst: Path, extra=()):
        cmd, argv, i = [], rec['arguments'], 0
        while i < len(argv):
            val = argv[i]
            if val == rec['file']:
                cmd.append(str(src))
            elif val == '-o':
                cmd += ['-o', str(dst)]
                i += 1
            elif val in ('-MF', '-MT', '-MQ', '-MJ'):
                i += 1
            elif val in ('-MD', '-MMD', '-MP'):
                pass
            elif val == '-Xclang' and argv[i + 1].startswith('-W'):
                i += 1
            elif not val.startswith('-W'):
                cmd.append(val)
            i += 1
        cmd += ['-Oz', '-Wall', '-Wextra', '-Wno-unused-parameter', '-Wno-unnecessary-virtual-specifier',
                '-Wno-c99-designator', '-Wno-reorder-init-list', '-Wno-deprecated-enum-enum-conversion',
                '-Wno-missing-designated-field-initializers', '-Wno-unknown-warning-option', '-Wno-sign-conversion',
                '-I', str(tree / '.cache/xnu-work/osfmk'), *extra]
        run(cmd, cwd=rec['directory'])

    def assemble(src_s: Path, dst_o: Path):
        run([*asm_base, '-c', str(src_s), '-o', str(dst_o)])

    # 1. Generate OriginalLegacyFramebufferABI.h for macOS 27.3 (26C5035r)
    abi_path = pkg / 'legacy-display-26C5035r.json'
    abi = json.loads(abi_path.read_text())
    BASE = abi.get('base_slots', 168)
    slide = int(abi['collection_slide'], 16)
    slots = [(int(t, 16), int(d, 16)) for t, d in abi['slots']]
    D, R, N = abi['display'], abi['request'], abi.get('notify', {})
    PROTOTYPES = abi['prototypes']
    by_slot = {slot: name for name, slot in abi['methods'].items()}
    PURE_TARGET = int(abi['pure_target'], 16)
    pure = {i for i, (t, _) in enumerate(slots) if t == PURE_TARGET}

    renames = []
    for base, (name, suffix) in abi['names'].items():
        mangled = f'_ZN25IOMobileFramebufferLegacy{len(name)}{name}{suffix}'
        slot = abi['methods'].get(base) or int(base[len('opaque'):])
        require(discriminator(mangled) == slots[slot][1], f'Name {name} diversity mismatch at slot {slot}')
        renames.append(f'#define {base} {name}\n')

    leaves = ' '.join(f'LEAF({i})' for i in abi['leaves'])
    protection_define = '#define NATIVE_LEGACY_PROTECTION_BITS 1\n' if 'protectionBits' in abi['methods'] else ''
    macos_constants = (
        '#define NATIVE_LEGACY_MACOS 1\n'
        f"static constexpr unsigned kLegacyCurrentSwap={D['current']};\n"
        f"static constexpr unsigned kRequestDropReasons={R.get('drop_reasons', 0)},kRequestSwapInfoA={R.get('swap_info_a', 0)},kRequestSwapInfoB={R.get('swap_info_b', 0)};\n"
        f"static constexpr unsigned kLegacySwapInfoTime={D.get('swap_info_time', 0)},kLegacySwapInfoHeld={D.get('swap_info_held', 0)};\n"
        f"static constexpr unsigned kNotifyAsyncReference={N.get('async_reference', 0)},kNotifyMask={N.get('mask', 0)},kNotifyLastTime={N.get('last_time', 0)};\n"
    )
    header = f'''// SPDX-License-Identifier: BSD-2-Clause-Patent
// Generated for arm64e macOS 27.3 (26C5035r) from {abi_path.name}.
#pragma once
#include <IOKit/IOService.h>
#include <libkern/libkern.h>
extern "C" OSObject *native_legacy_default_surface_create(OSObject *,uint32_t,uint32_t);
struct OriginalLegacySwapRequest;
struct OriginalLegacyStateRequest {{uint32_t skipRequested,requested,skipPowered,powered;uint8_t changed;uint8_t pad[11];}};
static constexpr unsigned kLegacyVsyncClients={D['vsync_clients']};
static constexpr unsigned kRequestRect0={R['rect0']},kRequestRect1={R['rect1']},kRequestMasks={R['masks']},kRequestOptions={R['options']},kRequestDims={R['dims']},kRequestSurfaces={R['surfaces']},kRequestNext={R['next']};
#define NATIVE_LEGACY_LEAVES(LEAF) {leaves}
#define NATIVE_LEGACY_DEFAULT_SURFACE 1
#define NATIVE_LEGACY_CANCEL_SWAPS 1
{protection_define}{macos_constants}static constexpr unsigned kLegacyDefaultSurface={D['default_surface']};
{''.join(renames)}class IOMobileFramebufferLegacy : public IOService {{
 OSDeclareAbstractStructors(IOMobileFramebufferLegacy)
 unsigned char originalPrivate[{abi['instance_size']}-sizeof(IOService)];
public:
 bool installDefaultSurface(uint32_t width,uint32_t height) {{
  auto self=reinterpret_cast<unsigned char *>(this);
  OSObject *root=nullptr,*surface=nullptr;
  memcpy(&surface,self+kLegacyDefaultSurface,sizeof(surface));
  if(surface)return true;
  memcpy(&root,self+{D['surface_root']},sizeof(root));
  if(!root)return false;
  surface=native_legacy_default_surface_create(root,width,height);
  if(!surface)return false;
  memcpy(self+kLegacyDefaultSurface,&surface,sizeof(surface));
  return true;
 }}
 void installBootDimensions(uint32_t width,uint32_t height) {{
  memcpy(reinterpret_cast<unsigned char *>(this)+{D['width']},&width,4);memcpy(reinterpret_cast<unsigned char *>(this)+{D['height']},&height,4);
 }}
 const OriginalLegacySwapRequest *pendingSwapRequest() const {{
  const OriginalLegacySwapRequest *request=nullptr;
  memcpy(&request,reinterpret_cast<const unsigned char *>(this)+{D['head']},sizeof(request));return request;
 }}
 const OriginalLegacySwapRequest *queuedAfter(const OriginalLegacySwapRequest *request) const {{
  if(!request)return nullptr;
  const OriginalLegacySwapRequest *next=nullptr;
  memcpy(&next,reinterpret_cast<const unsigned char *>(request)+kRequestNext,sizeof(next));return next;
 }}
 bool activateOnlyPendingSwap(const OriginalLegacySwapRequest *request) {{
  auto self=reinterpret_cast<unsigned char *>(this);
  auto bytes=reinterpret_cast<const unsigned char *>(request);
  const void *current=nullptr,*head=nullptr,*tail=nullptr,*next=nullptr,*previous=nullptr;
  memcpy(&current,self+{D['current']},8);memcpy(&head,self+{D['head']},8);memcpy(&tail,self+{D['tail']},8);
  if(!request || current || head!=request)return false;
  memcpy(&next,bytes+{R['next']},8);memcpy(&previous,bytes+{R['prev']},8);
  if(previous!=self+{D['head']})return false;
  if(next) {{
   const void *link=self+{D['head']};
   memcpy(const_cast<unsigned char *>(reinterpret_cast<const unsigned char *>(next))+{R['prev']},&link,8);
  }} else if(tail!=bytes+{R['next']})return false;
  memcpy(self+{D['current']},&request,8);
  if(next) {{memcpy(self+{D['head']},&next,8);}}
  else {{const void *empty=nullptr,*emptyTail=self+{D['head']};memcpy(self+{D['head']},&empty,8);memcpy(self+{D['tail']},&emptyTail,8);}}
  return true;
 }}
 void free() override;
 bool init(OSDictionary *properties=nullptr) override;
 IOReturn setProperties(OSObject *) override;
 void systemWillShutdown(IOOptionBits) override;
 IOService *probe(IOService *,SInt32 *) override;
 bool start(IOService *) override;
 void stop(IOService *) override;
 IOWorkLoop *getWorkLoop() const override;
 IOReturn newUserClient(task_t,void *,UInt32,IOUserClient **) override;
 IOReturn setPowerState(unsigned long,IOService *) override;
'''
    for i in range(BASE, len(slots)):
        if i in by_slot:
            header += f' virtual {PROTOTYPES[by_slot[i]]};\n'
        elif i in pure:
            header += f' virtual __attribute__((noreturn)) void opaque{i}()=0;\n'
        else:
            header += f' virtual __attribute__((deprecated("Unclassified ABI"))) void opaque{i}();\n'
    header += f'}};\nstatic_assert(sizeof(IOMobileFramebufferLegacy)=={abi["instance_size"]},"Actual original instance extent");\n'
    (out / 'OriginalLegacyFramebufferABI.h').write_text(header)

    # 2. Compile NativeLegacyDisplay.cpp (from upstream GopFramebuffer)
    gop_dir = tree / 'drivers/GopFramebuffer'
    disp_orig = gop_dir / 'NativeLegacyDisplay.cpp'
    disp_src = out / 'NativeLegacyDisplay.cpp'
    disp_text = disp_orig.read_text()
    old_pwr = '        OriginalLegacyStateRequest request={1,0,0,1,1,{}};'
    new_pwr = ('#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS\n'
               '        OriginalLegacyStateRequest request={0,1,0,1,1,{}};\n'
               '#else\n'
               '        OriginalLegacyStateRequest request={1,0,0,1,1,{}};\n'
               '#endif')
    if old_pwr in disp_text:
        disp_text = disp_text.replace(old_pwr, new_pwr, 1)

    # L420x performance patches (Write-Combining GOP + optional 1440x960->2880x1920 2x2 diff-blitter via fb-half-res=1):
    # 1) Map GOP DRAM framebuffer with Write-Combining (Normal-NC) instead of Device-nGnRnE (kIOMapInhibitCache).
    old_map = '        IOMemoryMap *mapping=provider->mapDeviceMemoryWithIndex(0,kIOMapInhibitCache);'
    new_map = (
        '        IOMemoryMap *mapping=provider->mapDeviceMemoryWithIndex(0,kIOMapWriteCombineCache);\n'
        '        if(!mapping)mapping=provider->mapDeviceMemoryWithIndex(0,kIOMapInhibitCache);'
    )
    require(old_map in disp_text, 'NativeLegacyDisplay.cpp GOP mapping anchor missing')
    disp_text = disp_text.replace(old_map, new_map, 1)

    # 2) Half-resolution logical display (fb-half-res=1): advertise 1440x960 to macOS (4x fewer llvmpipe pixels)
    #    while keeping the 2880x1920 physical GOP bootMapping.
    old_dim = (
        '            installBootDimensions((uint32_t)video.v_width,(uint32_t)video.v_height);\n'
        '            uint32_t width=0,height=0;getDisplayDimensions(&width,&height);\n'
        '            valid=width==video.v_width && height==video.v_height;'
    )
    new_dim = (
        '            uint32_t dispW=(uint32_t)video.v_width, dispH=(uint32_t)video.v_height;\n'
        '            unsigned halfRes=0; PE_parse_boot_argn("fb-half-res",&halfRes,sizeof(halfRes));\n'
        '            if(halfRes==1 && dispW>=1600 && (dispW&1)==0 && (dispH&1)==0){dispW/=2;dispH/=2;}\n'
        '            installBootDimensions(dispW,dispH);\n'
        '            uint32_t width=0,height=0;getDisplayDimensions(&width,&height);\n'
        '            valid=width==dispW && height==dispH;'
    )
    require(old_dim in disp_text, 'NativeLegacyDisplay.cpp installBootDimensions anchor missing')
    disp_text = disp_text.replace(old_dim, new_dim, 1)

    # 3) transferSwap(): allow 2x integer-scaled GOP scanout (video == 2*display) with 64-bit WC diff-blitter.
    old_chk = (
        '           PE_current_console(&video) || video.v_baseAddr!=bootMapping->getPhysicalAddress() ||\n'
        '           video.v_width!=width || video.v_height!=height || video.v_depth!=32 || video.v_rotate ||\n'
        '           !native_legacy_surface_bounds(width,height,video.v_rowBytes,bootMapping->getLength(),bootMapping->getLength())) {'
    )
    new_chk = (
        '           PE_current_console(&video) || video.v_baseAddr!=bootMapping->getPhysicalAddress() ||\n'
        '           !((video.v_width==width && video.v_height==height) || (video.v_width==width*2 && video.v_height==height*2)) ||\n'
        '           video.v_depth!=32 || video.v_rotate ||\n'
        '           !native_legacy_surface_bounds((uint32_t)video.v_width,(uint32_t)video.v_height,video.v_rowBytes,bootMapping->getLength(),bootMapping->getLength())) {'
    )
    require(old_chk in disp_text, 'NativeLegacyDisplay.cpp transferSwap video check anchor missing')
    disp_text = disp_text.replace(old_chk, new_chk, 1)

    old_blit = '        if(!nativeFull) {\n'
    new_blit = (
        '        const bool scale2x=(video.v_width==width*2 && video.v_height==height*2);\n'
        '        if(scale2x) {\n'
        '            if(!native_legacy_prepare_scanout()) {OSSafeReleaseNULL(source);native_legacy_transfer_observed(kIOReturnNotReady,request,0);return;}\n'
        '            uint64_t copyStart;__asm__ volatile("isb\\n\\tmrs %0, cntpct_el0":"=r"(copyStart));\n'
        '            uint64_t stored=0;\n'
        '            if(nativeFull && !half && (width&1)==0 && ((uintptr_t)bootMapping->getVirtualAddress()&7)==0 && (video.v_rowBytes&7)==0) {\n'
        '                const uint64_t need=(uint64_t)width*height*4;\n'
        '                if(!shadow && need<=(64ull<<20)){shadow=IOMallocAligned((vm_size_t)need,16384);if(shadow){shadowBytes=need;shadowValid=false;}}\n'
        '                const bool useDiff=(shadow && shadowBytes>=need);\n'
        '                const uintptr_t dstBase=(uintptr_t)bootMapping->getVirtualAddress();\n'
        '                const uintptr_t srcBase=(uintptr_t)source->getVirtualAddress();\n'
        '                const uint32_t words=width/2;\n'
        '                for(uint32_t row=0;row<height;++row) {\n'
        '                    const unsigned char *in=(const unsigned char *)(srcBase+(uint64_t)row*sourceStride);\n'
        '                    volatile uint64_t *out0=(volatile uint64_t *)(dstBase+(uint64_t)(row*2)*video.v_rowBytes);\n'
        '                    volatile uint64_t *out1=(volatile uint64_t *)(dstBase+(uint64_t)(row*2+1)*video.v_rowBytes);\n'
        '                    uint64_t *old=useDiff?(uint64_t *)((unsigned char *)shadow+(uint64_t)row*width*4):nullptr;\n'
        '                    uint32_t w=0;\n'
        '                    for(;w+8<=words;w+=8) {\n'
        '                        uint64_t v[8];\n'
        '                        __builtin_memcpy(v,in+(uint64_t)w*8,64);\n'
        '                        if(useDiff && shadowValid && !((v[0]^old[w])|(v[1]^old[w+1])|(v[2]^old[w+2])|(v[3]^old[w+3])|\n'
        '                                                       (v[4]^old[w+4])|(v[5]^old[w+5])|(v[6]^old[w+6])|(v[7]^old[w+7]))) continue;\n'
        '                        for(unsigned i=0;i<8;++i) {\n'
        '                            const uint64_t q=v[i];\n'
        '                            if(old)old[w+i]=q;\n'
        '                            const uint32_t p0=(uint32_t)q, p1=(uint32_t)(q>>32);\n'
        '                            const uint64_t d0=(uint64_t)p0|((uint64_t)p0<<32), d1=(uint64_t)p1|((uint64_t)p1<<32);\n'
        '                            const uint32_t dx=(w+i)*2;\n'
        '                            out0[dx]=d0; out0[dx+1]=d1; out1[dx]=d0; out1[dx+1]=d1;\n'
        '                        }\n'
        '                        stored+=256;\n'
        '                    }\n'
        '                    for(;w<words;++w) {\n'
        '                        uint64_t q; __builtin_memcpy(&q,in+(uint64_t)w*8,8);\n'
        '                        if(useDiff && shadowValid && q==old[w]) continue;\n'
        '                        if(old)old[w]=q;\n'
        '                        const uint32_t p0=(uint32_t)q, p1=(uint32_t)(q>>32);\n'
        '                        const uint64_t d0=(uint64_t)p0|((uint64_t)p0<<32), d1=(uint64_t)p1|((uint64_t)p1<<32);\n'
        '                        out0[w*2]=d0; out0[w*2+1]=d1; out1[w*2]=d0; out1[w*2+1]=d1;\n'
        '                        stored+=32;\n'
        '                    }\n'
        '                }\n'
        '                if(useDiff)shadowValid=true;\n'
        '            } else {\n'
        '                uint32_t dst2[4]={dstRect[0]*2,dstRect[1]*2,dstRect[2]*2,dstRect[3]*2};\n'
        '                const int blitted=native_legacy_blit_scaled(\n'
        '                    reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),\n'
        '                    bootMapping->getLength(),video.v_rowBytes,(uint32_t)video.v_width,(uint32_t)video.v_height,\n'
        '                    reinterpret_cast<const void *>(source->getVirtualAddress()),source->getLength(),sourceStride,\n'
        '                    srcRect,dst2,half?1:0,half?halfTable():nullptr,0xff000000U);\n'
        '                if(!blitted) {OSSafeReleaseNULL(source);native_legacy_transfer_observed(kIOReturnBadArgument,request,0);return;}\n'
        '                shadowValid=false; stored=(uint64_t)video.v_width*video.v_height*4;\n'
        '            }\n'
        '            __asm__ volatile("dsb sy" ::: "memory");\n'
        '            {uint64_t copyEnd;__asm__ volatile("isb\\n\\tmrs %0, cntpct_el0":"=r"(copyEnd));native_legacy_copy_timing_observed(copyEnd-copyStart,stored);}\n'
        '            OSSafeReleaseNULL(source);transferred=true;countFormat(half?9:8);obsPath(half?5:4);\n'
        '            native_legacy_transfer_observed(kIOReturnSuccess,request,length);\n'
        '            finishTransfer(request,false,mach_absolute_time());\n'
        '            return;\n'
        '        }\n'
        '        if(!nativeFull) {\n'
    )
    require(disp_text.count(old_blit) == 1, 'NativeLegacyDisplay.cpp !nativeFull anchor missing/ambiguous')
    disp_text = disp_text.replace(old_blit, new_blit, 1)

    # 4) Blank fill: clear full physical GOP dimensions (video.v_width x video.v_height) even when fb-half-res=1.
    old_blank = (
        '                if(!native_legacy_fill_pixels(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),\n'
        '                    bootMapping->getLength(),blank.v_rowBytes,bw,bh,0xff000000U)) {'
    )
    new_blank = (
        '                if(!native_legacy_fill_pixels(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),\n'
        '                    bootMapping->getLength(),blank.v_rowBytes,(uint32_t)blank.v_width,(uint32_t)blank.v_height,0xff000000U)) {'
    )
    if old_blank in disp_text:
        disp_text = disp_text.replace(old_blank, new_blank, 1)
    old_blank2 = (
        '            if(!native_legacy_fill_pixels(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),\n'
        '                bootMapping->getLength(),blank.v_rowBytes,bw,bh,0xff000000U)) {'
    )
    new_blank2 = (
        '            if(!native_legacy_fill_pixels(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),\n'
        '                bootMapping->getLength(),blank.v_rowBytes,(uint32_t)blank.v_width,(uint32_t)blank.v_height,0xff000000U)) {'
    )
    if old_blank2 in disp_text:
        disp_text = disp_text.replace(old_blank2, new_blank2, 1)
    disp_src.write_text(disp_text)
    disp_obj = out / 'NativeLegacyDisplay.o'
    compile_cpp(disp_src, disp_obj, ('-I', str(out), '-I', str(gop_dir)))

    raw = disp_obj.read_bytes()
    syms = object_symbols(raw)
    compiled = object_vtable(raw, syms, '__ZTV19NativeLegacyDisplay', len(slots) + 1)
    require(all(compiled[:len(slots)]) and not compiled[len(slots)], f'Exact {len(slots)}-entry NativeLegacyDisplay vtable')
    compiled = compiled[:len(slots)]
    for i, (name, word) in enumerate(compiled):
        require((word >> 63) and ((word >> 48) & 1) and ((word >> 49) & 3) == 0 and ((word >> 32) & 0xffff) == slots[i][1],
                f'Slot {i} ({name}) diversity mismatch')

    family = range(*(int(x, 16) for x in abi['family_text']))
    bindings = {name: int(va, 16) + slide for name, va in abi['bindings'].items()}
    owned, native = [], []
    for i, (name, _) in enumerate(compiled):
        if name.startswith(('__ZN19NativeLegacyDisplay', '__ZNK19NativeLegacyDisplay')):
            owned.append(i)
        elif '25IOMobileFramebufferLegacy' in name:
            require(i not in pure, f'Unresolved pure slot {i}')
            require(bindings.get(name, slots[i][0] + slide) == slots[i][0] + slide, f'Address conflict for {name}')
            bindings[name] = slots[i][0] + slide
        else:
            require(i < BASE and slots[i][0] not in family, f'Slot {i} ({name}) unexpected')
            native.append(i)
    require(pure <= set(owned), 'All pure virtual slots implemented')
    undefined = {n for n, _, k in syms if k == 1 and 'IOMobileFramebufferLegacy' in n}
    require(undefined <= set(bindings), f'Unbound Legacy imports: {sorted(undefined - set(bindings))}')

    DATA = {'__ZN25IOMobileFramebufferLegacy10gMetaClassE', '__ZTV25IOMobileFramebufferLegacy'}
    asm_text, asm_addrs = '.text\n.p2align 2\n', ''
    for name, va in sorted(bindings.items()):
        if name in DATA:
            asm_addrs += f'.globl {name}\n.set {name}, {va:#x}\n'
        else:
            asm_addrs += f'.globl {name}.original\n.set {name}.original, {va:#x}\n'
            asm_text += f'.globl {name}\n{name}:\n bti c\n b {name}.original\n'
    (out / 'original-bindings.S').write_text(asm_text)
    (out / 'original-addresses.S').write_text(asm_addrs)
    assemble(out / 'original-bindings.S', out / 'original-bindings.o')
    assemble(out / 'original-addresses.S', out / 'original-addresses.o')
    disp_late = out / 'NativeLegacyDisplay.late.o'
    make_late(objcopy, disp_obj, disp_late, 'NativeLegacyDisplay.cpp')

    # 3. Compile NativeGOPPresenter + L420xLegacyDisplayProbe + LegacyDisplaySupport27
    gop_obj = out / 'NativeGOPPresenter.o'
    gop_late = out / 'NativeGOPPresenter.late.o'
    compile_cpp(gop_dir / 'NativeGOPPresenter.cpp', gop_obj, ('-I', str(gop_dir)))
    make_late(objcopy, gop_obj, gop_late, 'NativeGOPPresenter.cpp')
    compile_cpp(pkg / 'L420xLegacyDisplayProbe.cpp', out / 'L420xLegacyDisplayProbe.o')

    support_src = out / 'LegacyDisplaySupport27.cpp'
    support_src.write_text('''// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <IOKit/IOMemoryDescriptor.h>
#include <libkern/c++/OSDictionary.h>
#include <libkern/c++/OSNumber.h>
extern "C" IOMemoryDescriptor *native_legacy_surface_descriptor(OSObject *);
extern "C" OSObject *native_legacy_surface_create(OSObject *,void *,OSDictionary *);
extern "C" IOReturn native_legacy_surface_allocate(OSObject *);
extern "C" uint64_t native_legacy_surface_width(OSObject *),native_legacy_surface_height(OSObject *);
extern "C" uint64_t native_legacy_surface_stride(OSObject *);
extern "C" uint32_t native_legacy_surface_format(OSObject *),native_legacy_surface_planes(OSObject *);
extern "C" OSObject *native_legacy_default_surface_create(OSObject *root,uint32_t width,uint32_t height) {
    if(!root || !width || !height || width>16384 || height>16384)return nullptr;
    const uint64_t stride=(uint64_t(width)*4+127)&~uint64_t(127);
    const uint64_t bytes=(stride*height+4095)&~uint64_t(4095);
    OSDictionary *properties=OSDictionary::withCapacity(6);
    if(!properties)return nullptr;
    const char *keys[]={"IOSurfaceWidth","IOSurfaceHeight","IOSurfaceBytesPerRow",
                        "IOSurfaceBytesPerElement","IOSurfacePixelFormat","IOSurfaceAllocSize"};
    const uint64_t values[]={width,height,stride,4,0x42475241,bytes};
    bool valid=true;
    for(unsigned i=0;i<6 && valid;++i) {
        OSNumber *number=OSNumber::withNumber(values[i],64);
        valid=number && properties->setObject(keys[i],number);
        if(number)number->release();
    }
    OSObject *surface=valid?native_legacy_surface_create(root,nullptr,properties):nullptr;
    properties->release();
    if(!surface){printf("l420x-fb: default surface factory failed\\n");return nullptr;}
    IOReturn status=native_legacy_surface_allocate(surface);
    IOMemoryDescriptor *memory=native_legacy_surface_descriptor(surface);
    valid=status==kIOReturnSuccess && memory && memory->getLength()>=bytes &&
          native_legacy_surface_width(surface)==width && native_legacy_surface_height(surface)==height &&
          native_legacy_surface_stride(surface)==stride && native_legacy_surface_format(surface)==0x42475241 &&
          native_legacy_surface_planes(surface)==0;
    printf("l420x-fb: default surface %p status 0x%x valid %u %ux%u stride %llu bytes %llu\\n",
           surface,status,valid,width,height,(unsigned long long)stride,(unsigned long long)bytes);
    if(!valid){surface->release();return nullptr;}
    return surface;
}
extern "C" uint64_t native_legacy_surface_allocation(OSObject *surface) {
    IOMemoryDescriptor *memory=native_legacy_surface_descriptor(surface);return memory?memory->getLength():0;
}
extern "C" {char boot_progress_ext[8][48];}
extern "C" int boot_progress_prepare_scanout(void) {return 1;}
extern "C" void boot_progress_cancel_scanout(void) {}
extern "C" void boot_progress_stage(const char *) {}
extern "C" int boot_progress_pulse_anchor(uintptr_t,uint64_t,unsigned,unsigned,unsigned) {return 0;}
extern "C" uint32_t native_ufs_dpu_map(unsigned,const uint64_t *,unsigned) {return 0;}
extern "C" volatile uint32_t native_ufs_dpu_state = 0;
extern "C" bool native_dpu_ubwc_ready(void) {return false;}
extern "C" bool native_dpu_ubwc_companion_matches(uint64_t,const IOMemoryDescriptor *,bool) {return false;}
extern "C" int native_gpu_trace_enabled(void) {return 0;}
extern "C" void native_gpu_trace_record(uint32_t,uint32_t,const uint64_t *,uint32_t) {}
extern "C" uint64_t native_legacy_surface_plane_offset(OSObject *,uint32_t) {return 0;}
extern "C" uint64_t native_legacy_surface_plane_stride(OSObject *,uint32_t) {return 0;}
extern "C" uint64_t native_legacy_surface_plane_width(OSObject *,uint32_t) {return 0;}
extern "C" uint64_t native_legacy_surface_plane_height(OSObject *,uint32_t) {return 0;}
extern "C" uint64_t native_legacy_surface_plane_element(OSObject *,uint32_t) {return 0;}
extern "C" uint64_t native_legacy_surface_plane_size(OSObject *,uint32_t) {return 0;}
extern "C" OSObject *native_legacy_surface_copy_value(OSObject *,const char *,uint32_t *) {return nullptr;}
extern "C" void native_soft_gpu_probe(void) {}
extern "C" void opd2513_log_putc(char) {}
extern "C" IOReturn qcom_dsi_backlight_set_level(int32_t) {return kIOReturnUnsupported;}
extern "C" IOReturn qcom_dsi_backlight_set_nits(int32_t) {return kIOReturnUnsupported;}
extern "C" IOReturn sheng_backlight_set_level(int32_t) {return kIOReturnUnsupported;}
extern "C" void sheng_display_standby_notify(bool) {}
extern "C" bool sheng_display_standby_wait_awake(void) {return true;}
extern "C" bool sheng_display_standby_mmio_ready(void) {return true;}
extern "C" int sheng_dpu_vblank_register(void (*)(void *),void *) {return kIOReturnUnsupported;}
extern "C" void sheng_dpu_vblank_arm(bool) {}
extern "C" uint64_t sheng_dpu_vblank_last_abs(void) {return 0;}
extern "C" void sheng_gpu_note_display_wait(void) {}
extern "C" void minimal_appleacm_probe(void) {}
extern "C" bool native_adreno_both_rings_fences(uint32_t *,uint32_t *,uint32_t *,uint32_t *) {return false;}
extern "C" bool native_adreno_fences(uint32_t *,uint32_t *) {return false;}
extern "C" bool native_adreno_fences_detail(uint32_t *,uint32_t *,uint32_t *) {return false;}
extern "C" bool native_adreno_surface_fence(uint64_t,uint64_t,uint64_t,void *) {return false;}
extern "C" void native_adreno_register_display_wake(void (*)(void *),void *) {}
extern "C" void native_adreno_arm_display_watch(uint32_t,uint32_t,uint32_t,bool) {}
extern "C" void native_adreno_disarm_display_watch(void) {}
extern "C" bool native_adreno_ring_done_lockfree(uint32_t [2],uint32_t *) {return false;}
extern "C" void native_adreno_scanout_released(void) {}
extern "C" int native_aks_per_user_not_found(void) {return 0;}
extern "C" int native_aks_soft_screen_lock(void) {return 1;}
extern "C" void native_aks_call_detail(uint32_t,uint32_t,uint64_t,int32_t) {}
extern "C" void native_dpu_set_scanout_slot(unsigned,uint64_t) {}
extern "C" bool native_dpu_retain_ubwc_companion(uint64_t,IOMemoryDescriptor **,uint32_t *,uint32_t *,uint32_t *) {return false;}
extern "C" bool native_dpu_query_ubwc_surface(uint64_t,uint32_t *,uint32_t *,uint32_t *,uint32_t *) {return false;}
''')
    compile_cpp(support_src, out / 'LegacyDisplaySupport27.o')

    # 4. Compile AppleKeyStoreState
    aks_src = tree / 'drivers/AppleKeyStoreState/NativeKeyStoreEvents.cpp'
    aks_obj = out / 'NativeKeyStoreEvents.o'
    aks_late = out / 'NativeKeyStoreEvents.late.o'
    compile_cpp(aks_src, aks_obj)
    make_late(objcopy, aks_obj, aks_late, 'NativeKeyStoreEvents.cpp')
    compile_cpp(pkg / 'KeyStoreProbe.cpp', out / 'KeyStoreProbe.o')

    # 5. Compile SoftwareAES
    aes_abi_path = pkg / 'software-aes-26C5035r.json'
    aes_abi = json.loads(aes_abi_path.read_text())
    require(aes_abi['kernelcache_sha256'] == abi['kernelcache_sha256'], 'AES fixture kernelcache mismatch')
    aes_dir = tree / 'drivers/SoftwareAES'
    aes_obj = out / 'NativeAES.o'
    compile_cpp(aes_dir / 'NativeAES.cpp', aes_obj, ('-DNATIVE_AES_DARWIN26=1', '-I', str(aes_dir)))
    aes_raw = aes_obj.read_bytes()
    aes_found = object_symbols(aes_raw)
    aes_slots = [(int(t, 16), int(d, 16)) for t, d in aes_abi['slots']]
    aes_pure = int(aes_abi['pure_target'], 16)
    aes_bindings = {n: int(v, 16) + slide for n, v in aes_abi['bindings'].items()}
    aes_family = ('19IOCryptoAccelerator', '16IOAESAccelerator')
    aes_entries = object_vtable(aes_raw, aes_found, '__ZTV9NativeAES', len(aes_slots) + 1)
    require(all(aes_entries[:len(aes_slots)]) and not aes_entries[len(aes_slots)], f'Exact {len(aes_slots)}-entry NativeAES vtable')
    aes_own = ('__ZN9NativeAES', '__ZNK9NativeAES')
    for i, (name, word) in enumerate(aes_entries[:len(aes_slots)]):
        require((word >> 63) and ((word >> 48) & 1) and ((word >> 49) & 3) == 0 and ((word >> 32) & 0xffff) == aes_slots[i][1],
                f'NativeAES slot {i} ({name}) diversity mismatch')
        if name.startswith(aes_own):
            continue
        if any(c in name for c in aes_family):
            require(aes_slots[i][0] != aes_pure, f'NativeAES pure slot {i}')
            require(aes_bindings.setdefault(name, aes_slots[i][0] + slide) == aes_slots[i][0] + slide, f'AES conflict {name}')
        else:
            require(i < BASE, f'NativeAES slot {i} ({name}) unexpected')
    aes_used = {n for n, _, k in aes_found if k == 1 and any(c in n for c in aes_family)}
    require(not (aes_used - set(aes_bindings)), f'Unbound AES imports: {sorted(aes_used - set(aes_bindings))}')
    aes_used |= {e[0] for e in aes_entries[:len(aes_slots)] if not e[0].startswith(aes_own) and any(c in e[0] for c in aes_family)}
    aes_text, aes_addrs = '.text\n.p2align 2\n', ''
    for name in sorted(aes_used):
        va = aes_bindings[name]
        if name.endswith('10gMetaClassE') or name.startswith('__ZTV'):
            aes_addrs += f'.globl {name}\n.set {name}, {va:#x}\n'
        else:
            aes_addrs += f'.globl {name}.original\n.set {name}.original, {va:#x}\n'
            aes_text += f'.globl {name}\n{name}:\n bti c\n b {name}.original\n'
    (out / 'aes-bindings.S').write_text(aes_text)
    (out / 'aes-addresses.S').write_text(aes_addrs)
    assemble(out / 'aes-bindings.S', out / 'aes-bindings.o')
    assemble(out / 'aes-addresses.S', out / 'aes-addresses.o')
    aes_late = out / 'NativeAES.late.o'
    make_late(objcopy, aes_obj, aes_late, 'NativeAES.cpp')
    compile_cpp(pkg / 'SoftwareAesProbe.cpp', out / 'SoftwareAesProbe.o')

    # 6. Compile KirinXhci (AppleUSBXHCI MMIO bridge for Kirin 9000C 0xEFC00000 + SPI 172)
    usb_out = out / 'kirin-xhci'
    usb_out.mkdir(parents=True, exist_ok=True)
    xhci_abi = json.loads((pkg / 'usb-xhci-26C5035r.json').read_text())
    require(xhci_abi['kernelcache_sha256'] == abi['kernelcache_sha256'], 'usb-xhci-26C5035r.json kernelcache mismatch')
    xhci_slots = [(int(t, 16), int(d, 16)) for t, d in xhci_abi['slots']]
    xhci_methods = {int(k): v for k, v in xhci_abi['methods'].items()}
    xhci_names = ({int(k): v for k, v in xhci_abi['macros'].items()} if 'macros' in xhci_abi else
                  {188: 'XHCI_DESIRED_POWER', 315: 'XHCI_READ64', 317: 'XHCI_WRITE64'})
    xhci_has_intr_hooks = {'isochronousInterrupt', 'ioInterrupt', 'ringDoorbell'} <= {m['name'] for m in xhci_methods.values()}
    xhci_header = '// Generated from usb-xhci-26C5035r.json; opaque private storage only.\n#pragma once\n#include <IOKit/IOService.h>\nclass IOInterruptEventSource;\n'
    if xhci_has_intr_hooks:
        xhci_header += '#define KIRIN_XHCI_HAS_INTR_HOOKS 1\n'
    for slot, macro in xhci_names.items():
        xhci_header += f'#define {macro} {xhci_methods[slot]["name"]}\n'
    xhci_header += f'''class AppleUSBXHCI : public IOService {{
 OSDeclareAbstractStructors(AppleUSBXHCI)
 unsigned char originalPrivate[{xhci_abi['instance_size']}-sizeof(IOService)];
public:
 void free() override;
 bool init(OSDictionary *properties=nullptr) override;
 IOReturn setProperties(OSObject *) override;
 bool didTerminate(IOService *,IOOptionBits,bool *) override;
 void systemWillShutdown(IOOptionBits) override;
 void registerService(IOOptionBits options=0) override;
 bool start(IOService *) override;
 void stop(IOService *) override;
 bool open(IOService *,IOOptionBits options=0,void *arg=nullptr) override;
 void close(IOService *,IOOptionBits options=0) override;
 bool handleOpen(IOService *,IOOptionBits,void *) override;
 void handleClose(IOService *,IOOptionBits) override;
 bool handleIsOpen(const IOService *) const override;
 bool terminate(IOOptionBits options=0) override;
 bool matchPropertyTable(OSDictionary *,SInt32 *) override;
 bool attach(IOService *) override;
 IOWorkLoop *getWorkLoop() const override;
 IOReturn message(UInt32,IOService *,void *arg=nullptr) override;
 void PMstop() override;
 IOReturn setPowerState(unsigned long,IOService *) override;
 unsigned long maxCapabilityForDomainState(IOPMPowerFlags) override;
 unsigned long initialPowerStateForDomainState(IOPMPowerFlags) override;
 IOReturn powerStateWillChangeTo(IOPMPowerFlags,unsigned long,IOService *) override;
 IOReturn powerStateDidChangeTo(IOPMPowerFlags,unsigned long,IOService *) override;
'''
    for i in range(xhci_abi.get('base_slots', 168), len(xhci_slots)):
        m = xhci_methods[i]
        xhci_header += f' virtual {m["returns"]} {m["name"]}({m["parameters"]});\n'
    xhci_header += f'}};\nstatic_assert(sizeof(AppleUSBXHCI)=={xhci_abi["instance_size"]},"Original controller instance size");\n'
    (usb_out / 'OriginalUsbXhciABI.h').write_text(xhci_header)

    xhci_o = usb_out / 'KirinXhci.o'
    usb_probe_o = usb_out / 'KirinUsbProbe.o'
    compile_cpp(pkg / 'KirinXhci.cpp', xhci_o, ('-I', str(usb_out)))
    compile_cpp(pkg / 'KirinUsbProbe.cpp', usb_probe_o, ('-I', str(usb_out)))

    xhci_raw = xhci_o.read_bytes()
    xhci_found = object_symbols(xhci_raw)
    xhci_bindings = {n: int(v, 16) + slide for n, v in xhci_abi['bindings'].items()}
    xhci_vt = '__ZTV9KirinXhci'
    xhci_entries = object_vtable(xhci_raw, xhci_found, xhci_vt, len(xhci_slots))
    require(all(xhci_entries), f'{xhci_vt}: expected {len(xhci_slots)} AppleUSBXHCI entries')
    for i, (name, word) in enumerate(xhci_entries):
        require((word >> 63) and ((word >> 48) & 1) and ((word >> 49) & 3) == 0 and ((word >> 32) & 0xffff) == xhci_slots[i][1],
                f'{xhci_vt} slot {i} ({name}) diversity mismatch')
        if '12AppleUSBXHCI' in name:
            require(xhci_bindings.setdefault(name, xhci_slots[i][0] + slide) == xhci_slots[i][0] + slide, f'{name} conflict')
        elif '9KirinXhci' not in name:
            require(i < xhci_abi.get('base_slots', 168), f'{xhci_vt} slot {i} ({name}) unexpected')
    xhci_by_div = {d: i for i, (_, d) in enumerate(xhci_slots)}
    for name in sorted({n for n, _, k in xhci_found if k == 1 and '12AppleUSBXHCI' in n} - set(xhci_bindings)):
        slot = xhci_by_div.get(discriminator(name[1:]))
        require(slot is not None, f'{name}: concrete AppleUSBXHCI slot')
        xhci_bindings[name] = xhci_slots[slot][0] + slide

    XHCI_DATA = {'__ZN12AppleUSBXHCI10gMetaClassE', '__ZTV12AppleUSBXHCI'}
    usb_text, usb_addrs = '.text\n.p2align 2\n', ''
    for name, va in sorted(xhci_bindings.items()):
        if name in XHCI_DATA:
            usb_addrs += f'.globl {name}\n.set {name}, {va:#x}\n'
        else:
            usb_addrs += f'.globl {name}.original\n.set {name}.original, {va:#x}\n'
            usb_text += f'.globl {name}\n{name}:\n bti c\n b {name}.original\n'
    (usb_out / 'xhci-bindings.S').write_text(usb_text)
    (usb_out / 'xhci-addresses.S').write_text(usb_addrs)
    assemble(usb_out / 'xhci-bindings.S', usb_out / 'xhci-bindings.o')
    assemble(usb_out / 'xhci-addresses.S', usb_out / 'xhci-addresses.o')
    xhci_late = usb_out / 'KirinXhci.late.o'
    make_late(objcopy, xhci_o, xhci_late, 'KirinXhci.cpp')

    # 7. Compile Source IOBlockStorageDevice + NativeRamBlock + KirinUsbRootAuth (macOS 27.3 TARGET_OS_OSX=1)
    stg_out = out / 'kirin-storage'
    stg_out.mkdir(parents=True, exist_ok=True)
    storage_ref = tree / 'refer/IOStorageFamily'
    require(storage_ref.is_dir(), f'refer/IOStorageFamily missing at {storage_ref}')
    run(['python3', str(tree / 'scripts/prepare-storage-headers.py'),
         '--source', str(storage_ref),
         '--revision', '7edb88fbae296fb7c8ce2f64e115e116e566d51c',
         '--output', str(stg_out / 'headers')])
    osx_hdr = stg_out / 'macos-target.h'
    osx_hdr.write_text(
        '/* Force macOS IOStorageFamily ABI on iOS-triple kernel build */\n'
        '#include <TargetConditionals.h>\n'
        '#undef TARGET_OS_OSX\n'
        '#define TARGET_OS_OSX 1\n'
    )
    ioblk_src = stg_out / 'IOBlockStorageDevice.cpp'
    orig_ioblk = (storage_ref / 'IOBlockStorageDevice.cpp').read_text()
    ioblk_macro = 'OSDefineMetaClassAndAbstractStructors(IOBlockStorageDevice,IOService)'
    require(orig_ioblk.count(ioblk_macro) == 1, 'Pinned IOBlockStorageDevice macro changed')
    ioblk_src.write_text(orig_ioblk.replace(ioblk_macro, '''
extern "C" const OSMetaClass *native_source_storage_parent(void);
OSDefineMetaClassWithInit(IOBlockStorageDevice, IOService, )
IOBlockStorageDevice::MetaClass::MetaClass()
    : OSMetaClass("UniXNUBlockStorageDevice", native_source_storage_parent(), sizeof(IOBlockStorageDevice)) {}
OSDefineAbstractStructors(IOBlockStorageDevice, IOService)
OSDefineOperatorMethods(IOBlockStorageDevice)
'''))
    ram_dir = tree / 'drivers/RamBlock'
    ram_src = ram_dir / 'NativeRamBlock.cpp'
    require(ram_src.is_file(), f'NativeRamBlock.cpp missing at {ram_src}')
    stg_flags = ('-I', str(stg_out / 'headers/include'), '-I', str(ram_dir), '-include', str(osx_hdr))
    ioblk_o = stg_out / 'IOBlockStorageDevice.o'
    ram_o = stg_out / 'NativeRamBlock.o'
    auth_o = stg_out / 'KirinUsbRootAuth.o'
    compile_cpp(ioblk_src, ioblk_o, (*stg_flags, '-Wno-error'))
    compile_cpp(ram_src, ram_o, stg_flags)
    compile_cpp(pkg / 'KirinUsbRootAuth.cpp', auth_o, stg_flags)
    ioblk_late = stg_out / 'IOBlockStorageDevice.late.o'
    ram_late = stg_out / 'NativeRamBlock.late.o'
    make_late(objcopy, ioblk_o, ioblk_late, 'IOBlockStorageDevice.cpp')
    make_late(objcopy, ram_o, ram_late, 'NativeRamBlock.cpp')

    # 8. Compile KirinEthernet virtual en0 (clocksyncd / IOTimeSyncFamily clock for WindowServer)
    eth_out = out / 'kirin-ethernet'
    eth_out.mkdir(parents=True, exist_ok=True)
    eth_abi = json.loads((pkg / 'net-ether-26C5035r.json').read_text())
    require(eth_abi['kernelcache_sha256'] == abi['kernelcache_sha256'], 'net-ether-26C5035r.json kernelcache mismatch')
    macsdk = run(['xcrun', '--sdk', 'macosx', '--show-sdk-path']).strip()
    ionet = tree / '.cache/IONetworkingFamily-188'
    if not (ionet / 'IONetworkController.h').is_file():
        run(['git', 'clone', '-q', '--depth', '1', '--branch', 'IONetworkingFamily-188',
             'https://github.com/apple-oss-distributions/IONetworkingFamily.git', str(ionet)])
    ionet_inc = eth_out / 'include/IOKit'
    ionet_inc.mkdir(parents=True, exist_ok=True)
    if not (ionet_inc / 'network').exists():
        (ionet_inc / 'network').symlink_to(ionet)
    eth_o = eth_out / 'KirinEthernet.o'
    compile_cpp(pkg / 'KirinEthernet.cpp', eth_o, (
        '-I', str(eth_out / 'include'),
        '-idirafter', f'{macsdk}/System/Library/Frameworks/Kernel.framework/Headers',
        f'-DKIRIN_ETHERNET_CONTROLLER_SIZE={eth_abi["instance_size"]}',
        f'-DKIRIN_ETHERNET_INTERFACE_SIZE={eth_abi["interface_instance_size"]}',
    ))
    eth_raw = eth_o.read_bytes()
    eth_found = object_symbols(eth_raw)
    eth_pure = int(eth_abi['pure_target'], 16)
    eth_bindings = {n: int(v, 16) + slide for n, v in eth_abi['bindings'].items()}
    eth_family = tuple(f'{len(c)}{c}' for c in (
        'IONetworkController', 'IOEthernetController', 'IONetworkMedium',
        'IONetworkInterface', 'IOEthernetInterface', 'IOOutputQueue',
    ))
    eth_used = {n for n, _, k in eth_found if k == 1 and any(c in n for c in eth_family)}

    def check_net_vtable(cls: str, base_cls: str, vslots):
        vt = f'__ZTV{len(cls)}{cls}'
        own = (f'__ZN{len(cls)}{cls}', f'__ZNK{len(cls)}{cls}')
        entries = object_vtable(eth_raw, eth_found, vt, len(vslots) + 1)
        require(all(entries[:len(vslots)]) and not entries[len(vslots)], f'{vt}: expected {len(vslots)} {base_cls} slots')
        override_slot = {}
        for idx, (sname, word) in enumerate(entries[:len(vslots)]):
            require((word >> 63) and ((word >> 48) & 1) and ((word >> 49) & 3) == 0 and ((word >> 32) & 0xffff) == vslots[idx][1],
                    f'{vt} slot {idx} ({sname}) diversity mismatch')
            if sname.startswith(own):
                override_slot[sname[len(own[0]) if sname.startswith(own[0]) else len(own[1]):]] = idx
            elif any(c in sname for c in eth_family):
                require(vslots[idx][0] != eth_pure, f'{vt} slot {idx} pure')
                require(eth_bindings.setdefault(sname, vslots[idx][0] + slide) == vslots[idx][0] + slide, f'{vt} slot {idx} conflict')
            else:
                require(idx < BASE, f'{vt} slot {idx} ({sname}) unexpected')
        for sname in sorted(eth_used - set(eth_bindings)):
            tail = next((sname[len(q):] for q in (f'__ZN{len(base_cls)}{base_cls}', f'__ZNK{len(base_cls)}{base_cls}') if sname.startswith(q)), None)
            if tail in override_slot:
                eth_bindings[sname] = vslots[override_slot[tail]][0] + slide
        eth_used.update(e[0] for e in entries[:len(vslots)] if not e[0].startswith(own) and any(c in e[0] for c in eth_family))

    eth_slots = [(int(t, 16), int(d, 16)) for t, d in eth_abi['slots']]
    iface_slots = [(int(t, 16), int(d, 16)) for t, d in eth_abi['interface_slots']]
    check_net_vtable('KirinEthernet', 'IOEthernetController', eth_slots)
    check_net_vtable('KirinWifiInterface', 'IOEthernetInterface', iface_slots)
    require(not (eth_used - set(eth_bindings)), f'Unbound Ethernet imports: {sorted(eth_used - set(eth_bindings))}')
    eth_text, eth_addrs = '.text\n.p2align 2\n', ''
    for name in sorted(eth_used):
        va = eth_bindings[name]
        if name.endswith('10gMetaClassE') or name.startswith('__ZTV'):
            eth_addrs += f'.globl {name}\n.set {name}, {va:#x}\n'
        else:
            eth_addrs += f'.globl {name}.original\n.set {name}.original, {va:#x}\n'
            eth_text += f'.globl {name}\n{name}:\n bti c\n b {name}.original\n'
    (eth_out / 'eth-bindings.S').write_text(eth_text)
    (eth_out / 'eth-addresses.S').write_text(eth_addrs)
    assemble(eth_out / 'eth-bindings.S', eth_out / 'eth-bindings.o')
    assemble(eth_out / 'eth-addresses.S', eth_out / 'eth-addresses.o')
    eth_late = eth_out / 'KirinEthernet.late.o'
    make_late(objcopy, eth_o, eth_late, 'KirinEthernet.cpp')

    # 8b. Compile KirinSoftGpu (AGXAccelerator : IOAccelerator for Metal2Vulkan + Mesa lavapipe)
    soft_gpu_o = out / 'KirinSoftGpu.o'
    compile_cpp(pkg / 'KirinSoftGpu.cpp', soft_gpu_o)

    # 9. Archive into libNativeLegacyDisplay.late.a + emit build-report.json
    archive = out / 'libNativeLegacyDisplay.late.a'
    archive.unlink(missing_ok=True)
    archive_objs = [
        disp_late, out / 'original-bindings.o', out / 'original-addresses.o',
        out / 'L420xLegacyDisplayProbe.o', out / 'LegacyDisplaySupport27.o', gop_late,
        out / 'KeyStoreProbe.o', aks_late,
        aes_late, out / 'aes-bindings.o', out / 'aes-addresses.o', out / 'SoftwareAesProbe.o',
        xhci_late, usb_out / 'xhci-bindings.o', usb_out / 'xhci-addresses.o', usb_probe_o,
        ioblk_late, ram_late, auth_o,
        eth_late, eth_out / 'eth-bindings.o', eth_out / 'eth-addresses.o',
        soft_gpu_o,
    ]
    ar_cmd = ['xcrun', 'ar', 'rcs', str(archive), *map(str, archive_objs)] if shutil.which('xcrun') else ['ar', 'rcs', str(archive), *map(str, archive_objs)]
    run(ar_cmd)

    # Record only in-tree source hashes for build-xnu-4k-baseline.sh verification
    tree_sources = [
        gop_dir / 'NativeLegacyDisplay.cpp',
        gop_dir / 'NativeGOPPresenter.cpp',
        aks_src,
        aes_dir / 'NativeAES.cpp',
    ]
    (out / 'build-report.json').write_text(json.dumps(dict(
        source_sha256={str(p.relative_to(tree)): sha(p) for p in tree_sources if p.is_file()},
        generated_abi_sha256=sha(out / 'OriginalLegacyFramebufferABI.h'),
        kernelcache_sha256=abi['kernelcache_sha256'],
        compiled_object_sha256=sha(disp_obj),
        late_object_sha256=sha(disp_late),
        archive_sha256=sha(archive),
        bindings={n: hex(v) for n, v in bindings.items()},
        virtual_entries=len(slots),
        owned_entries=owned,
        inherited_native_entries=native,
        original_bindings='fixed-collection-addresses',
        original_instructions_modified=False,
    ), indent=2) + '\n')
    print(f'SUCCESS L420x drivers (GopFramebuffer + AKS + SoftwareAES + KirinXhci): '
          f'{len(bindings)} Legacy + {len(aes_used)} AES + {len(xhci_bindings)} XHCI bindings -> '
          f'{archive} ({archive.stat().st_size} B)')


if __name__ == '__main__':
    main()
