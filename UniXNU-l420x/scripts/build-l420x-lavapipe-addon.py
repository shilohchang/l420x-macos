#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build arm64e macOS 27.3 (26C5035r) Software Metal 3 Runtime Addon for L420x:
  1. Minimal arm64e static LLVM (AArch64 + OrcJIT + JITLink + Passes, PAC-safe dlsym)
  2. Mesa lavapipe (libvulkan_lvp.dylib -> libvulkan_freedreno.dylib, arm64e CPU Vulkan 1.4 ICD)
  3. UniXNU NativeAdrenoMetal.bundle (metal2vulkan Rust arm64e bridge + IOGPUMetalDevice shim)
  4. macOS 27.3 NGPUADD2 gpuaddon.bin (/Library/GPUBundles + bootshim + desktop helpers + CAUseSWCursor)
  5. Updated kernel.macho.trustcache (Apple IPSW trust caches + all verified addon Mach-O CDHashes)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib

STAMP_VERSION = 'l420x-lvp-arm64e-v1'
MESA_COMMIT = '85fda3b36405bcaea8bffc64aa4f2651dc90770d'
MESA_MIRROR = 'https://chromium.googlesource.com/external/gitlab.freedesktop.org/mesa/mesa'
MESA_UPSTREAM = 'https://gitlab.freedesktop.org/mesa/mesa.git'
LLVM_MODULES = (
    'bitwriter', 'engine', 'mcdisassembler', 'mcjit', 'core',
    'executionengine', 'scalaropts', 'transformutils', 'instcombine',
    'coroutines', 'orcjit', 'jitlink', 'aarch64',
)


def log(msg: str):
    print(f'== [l420x-lavapipe] {msg}', flush=True)


def run(cmd, **kwargs):
    print('+', ' '.join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True, **kwargs)


def capture(cmd, **kwargs) -> str:
    return subprocess.check_output([str(c) for c in cmd], text=True, **kwargs).strip()


def find_brew_llvm_bin() -> Path:
    for prefix in ('/opt/homebrew/opt/llvm@21/bin', '/usr/local/opt/llvm@21/bin',
                   '/opt/homebrew/opt/llvm/bin', '/usr/local/opt/llvm/bin'):
        p = Path(prefix)
        if (p / 'llvm-config').is_file() and (p / 'llvm-tblgen').is_file():
            return p
    cfg = shutil.which('llvm-config')
    if cfg:
        return Path(cfg).resolve().parent
    raise SystemExit('FATAL: Homebrew llvm (llvm-config + llvm-tblgen) not found')


def write_llvm_config_wrapper(wrapper_path: Path, host_llvm_config: Path, arm64e_prefix: Path):
    wrapper_path.parent.mkdir(parents=True, exist_ok=True)
    host_prefix = capture([host_llvm_config, '--prefix'])
    host_inc = capture([host_llvm_config, '--includedir'])
    host_lib = capture([host_llvm_config, '--libdir'])
    script = f"""#!/usr/bin/env python3
from pathlib import Path
import subprocess, sys
HOST_CFG = {str(host_llvm_config)!r}
HOST_PREFIX = {host_prefix!r}
HOST_INC = {host_inc!r}
HOST_LIB = {host_lib!r}
PREFIX = {str(arm64e_prefix)!r}
INC = {str(arm64e_prefix / 'include')!r}
LIB = {str(arm64e_prefix / 'lib')!r}
LIB_PATH = Path(LIB)

args = sys.argv[1:]
if args == ['--shared-mode'] or '--link-static' in args and '--shared-mode' in args:
    print('static')
    sys.exit(0)
if args == ['--has-rtti']:
    print('YES')
    sys.exit(0)
if args == ['--system-libs'] or args == ['--link-static', '--system-libs']:
    print('-lm -lpthread')
    sys.exit(0)

forward = ['aarch64' if a in ('native', 'nativecodegen') else a for a in args if a != '--link-shared']
if '--libs' in forward or '--libfiles' in forward or '--libnames' in forward:
    if '--link-static' not in forward:
        forward = ['--link-static'] + forward
out = subprocess.check_output([HOST_CFG, *forward], text=True)
out = out.replace(HOST_INC, INC).replace(HOST_LIB, LIB).replace(HOST_PREFIX, PREFIX)

def keep_token(t: str) -> bool:
    if t in ('-lz', '-lzstd', '-lcurses', '-lncurses', '-lxml2', '-ledit'):
        return False
    if t.startswith('-l') and (t[2:].startswith('LLVM') or t[2:].startswith('Polly')):
        return (LIB_PATH / f'lib{{t[2:]}}.a').is_file()
    if t.endswith('.a') and ('/libLLVM' in t or '/libPolly' in t):
        return Path(t).is_file()
    if t.endswith('.a') and (t.startswith('libLLVM') or t.startswith('libPolly')):
        return (LIB_PATH / t).is_file()
    return True

tokens = []
for line in out.splitlines():
    kept = [t for t in line.split() if keep_token(t)]
    tokens.append(' '.join(kept))
sys.stdout.write('\\n'.join(tokens) + ('\\n' if out.endswith('\\n') else ''))
"""
    wrapper_path.write_text(script)
    wrapper_path.chmod(0o755)


def ensure_arm64e_llvm(cache_dir: Path, sdk: str) -> Path:
    brew_bin = find_brew_llvm_bin()
    host_cfg = brew_bin / 'llvm-config'
    host_tblgen = brew_bin / 'llvm-tblgen'
    llvm_ver = capture([host_cfg, '--version'])
    libnames = capture([host_cfg, '--link-static', '--libnames', *LLVM_MODULES]).split()
    if not libnames:
        raise SystemExit('FATAL: llvm-config returned empty --libnames')
    ninja_targets = []
    for name in libnames:
        if not (name.startswith('libLLVM') and name.endswith('.a')):
            raise SystemExit(f'FATAL: unexpected LLVM static lib name: {name}')
        ninja_targets.append(name[3:-2])

    stamp_file = cache_dir / 'stamp.json'
    expected_stamp = {
        'stamp_version': STAMP_VERSION,
        'llvm_version': llvm_ver,
        'triple': 'arm64e-apple-macos27.0',
        'libs': sorted(libnames),
    }
    if stamp_file.is_file():
        try:
            saved = json.loads(stamp_file.read_text())
        except Exception:
            saved = None
        if (saved == expected_stamp and
                (cache_dir / 'include/llvm/Config/llvm-config.h').is_file() and
                all((cache_dir / 'lib' / n).is_file() for n in libnames)):
            write_llvm_config_wrapper(cache_dir / 'bin/llvm-config', host_cfg, cache_dir)
            log(f'Reusing cached arm64e LLVM {llvm_ver} ({len(libnames)} archives) at {cache_dir}')
            return cache_dir

    log(f'Building minimal arm64e static LLVM {llvm_ver} ({len(ninja_targets)} archives)...')
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix='l420x-llvm-build-') as td:
        work = Path(td)
        src = work / 'llvm-project'
        tag = f'llvmorg-{llvm_ver}'
        run(['git', 'clone', '--depth=1', '--filter=blob:none', '--sparse',
             '--branch', tag, 'https://github.com/llvm/llvm-project.git', src])
        run(['git', '-C', src, 'sparse-checkout', 'set', 'llvm', 'cmake', 'third-party', 'libc'])

        # Patch DynamicLibrary::HandleSet::DLSym on arm64e so external host symbols
        # (sinf/cosf/memcpy/...) resolved by ORC JIT / MCJIT have upper PAC signature bits
        # stripped via xpaci before arm64 JIT code branches through Mach-O GOT/PLT stubs.
        dyn_inc = src / 'llvm/lib/Support/Unix/DynamicLibrary.inc'
        dyn_txt = dyn_inc.read_text()
        old_dlsym = '  return ::dlsym(Handle, Symbol);'
        new_dlsym = (
            '  void *p = ::dlsym(Handle, Symbol);\n'
            '#if defined(__APPLE__) && __has_feature(ptrauth_calls)\n'
            '  if (p) __asm__("xpaci %0" : "+r"(p));\n'
            '#endif\n'
            '  return p;'
        )
        if old_dlsym not in dyn_txt:
            raise SystemExit('FATAL: expected return ::dlsym(Handle, Symbol); in llvm/lib/Support/Unix/DynamicLibrary.inc')
        dyn_inc.write_text(dyn_txt.replace(old_dlsym, new_dlsym, 1))

        clang = capture(['xcrun', '--sdk', 'macosx', '--find', 'clang'])
        clangxx = capture(['xcrun', '--sdk', 'macosx', '--find', 'clang++'])
        bdir = work / 'build'
        flags = '-target arm64e-apple-macos27.0 -O2 -DNDEBUG'
        run([
            'cmake', '-G', 'Ninja', '-S', src / 'llvm', '-B', bdir,
            '-DCMAKE_BUILD_TYPE=Release',
            '-DCMAKE_SYSTEM_NAME=Darwin',
            '-DCMAKE_SYSTEM_PROCESSOR=arm64',
            '-DCMAKE_TRY_COMPILE_TARGET_TYPE=STATIC_LIBRARY',
            f'-DCMAKE_OSX_SYSROOT={sdk}',
            f'-DCMAKE_C_COMPILER={clang}',
            f'-DCMAKE_CXX_COMPILER={clangxx}',
            f'-DCMAKE_C_FLAGS={flags}',
            f'-DCMAKE_CXX_FLAGS={flags}',
            f'-DLLVM_TABLEGEN={host_tblgen}',
            '-DLLVM_DEFAULT_TARGET_TRIPLE=arm64-apple-darwin',
            '-DLLVM_HOST_TRIPLE=arm64-apple-darwin',
            '-DLLVM_TARGETS_TO_BUILD=AArch64',
            '-DLLVM_ENABLE_RTTI=ON',
            '-DLLVM_ENABLE_EH=OFF',
            '-DLLVM_BUILD_TOOLS=OFF',
            '-DLLVM_INCLUDE_TOOLS=OFF',
            '-DLLVM_BUILD_UTILS=OFF',
            '-DLLVM_INCLUDE_UTILS=OFF',
            '-DLLVM_INCLUDE_TESTS=OFF',
            '-DLLVM_INCLUDE_EXAMPLES=OFF',
            '-DLLVM_INCLUDE_BENCHMARKS=OFF',
            '-DLLVM_ENABLE_TERMINFO=OFF',
            '-DLLVM_ENABLE_ZLIB=OFF',
            '-DLLVM_ENABLE_ZSTD=OFF',
            '-DLLVM_ENABLE_LIBXML2=OFF',
            '-DLLVM_ENABLE_LIBEDIT=OFF',
            '-DLLVM_ENABLE_BACKTRACES=OFF',
            f'-DCMAKE_INSTALL_PREFIX={cache_dir}',
        ])
        run(['ninja', '-C', bdir, 'install-llvm-headers', *ninja_targets])
        # Copy generated Config headers from build/include as well in case install-llvm-headers missed any
        shutil.copytree(bdir / 'include', cache_dir / 'include', dirs_exist_ok=True)
        libdir = cache_dir / 'lib'
        libdir.mkdir(parents=True, exist_ok=True)
        for name in libnames:
            candidate = bdir / 'lib' / name
            if not candidate.is_file():
                raise SystemExit(f'FATAL: expected built LLVM archive missing: {candidate}')
            shutil.copyfile(candidate, libdir / name)

    write_llvm_config_wrapper(cache_dir / 'bin/llvm-config', host_cfg, cache_dir)
    stamp_file.write_text(json.dumps(expected_stamp, indent=2) + '\n')
    log(f'Built arm64e static LLVM {llvm_ver}: {len(libnames)} archives cached at {cache_dir}')
    return cache_dir


def patch_mesa_for_darwin_arm64e_lavapipe(mesa_dir: Path):
    marker = mesa_dir / '.l420x-lavapipe-patched'
    if marker.is_file():
        return

    # 0. meson.build: link static LLVMOrcJIT + LLVMJITLink + LLVMPasses directly instead of LLVMLTO/Polly
    p = mesa_dir / 'meson.build'
    s = p.read_text()
    old_llvm_mod = (
        "if draw_with_llvm\n"
        "  llvm_modules += 'native'\n"
        "  # lto is needded with LLVM>=15, but we don't know what LLVM verrsion we are using yet\n"
        "  llvm_optional_modules += ['lto']\n"
        "endif"
    )
    new_llvm_mod = (
        "if draw_with_llvm\n"
        "  llvm_modules += ['native', 'orcjit', 'jitlink', 'passes']\n"
        "endif"
    )
    assert old_llvm_mod in s, 'meson.build draw_with_llvm anchor missing'
    p.write_text(s.replace(old_llvm_mod, new_llvm_mod, 1))

    # 1. src/util/os_misc.c: Darwin sysctl physical memory & page size with sandbox-safe fallbacks
    p = mesa_dir / 'src/util/os_misc.c'
    s = p.read_text()
    s = s.replace('#if HAVE_SYSCONF\n   const long phys_pages = sysconf(_SC_PHYS_PAGES);',
                  '#if HAVE_SYSCONF && !DETECT_OS_APPLE\n   const long phys_pages = sysconf(_SC_PHYS_PAGES);')
    s = s.replace('#if HAVE_SYSCONF\n   const long page_size = sysconf(_SC_PAGESIZE);',
                  '#if HAVE_SYSCONF && !DETECT_OS_APPLE\n   const long page_size = sysconf(_SC_PAGESIZE);')
    p.write_text(s)

    # 1b. src/c11/impl/threads_posix.c: 8 MiB worker thread stack on Darwin (macOS pthreads default to 512 KiB,
    #     which overflows inside LLVM PassBuilder / SelectionDAGISel / nir passes on vk_queue & llvmpipe threads)
    p = mesa_dir / 'src/c11/impl/threads_posix.c'
    s = p.read_text()
    old_thrd = (
        '    if (pthread_create(thr, NULL, impl_thrd_routine, pack) != 0) {\n'
        '        free(pack);\n'
        '        return thrd_error;\n'
        '    }'
    )
    new_thrd = (
        '#ifdef __APPLE__\n'
        '    pthread_attr_t attr;\n'
        '    pthread_attr_init(&attr);\n'
        '    pthread_attr_setstacksize(&attr, 8u << 20);\n'
        '    int create_rc = pthread_create(thr, &attr, impl_thrd_routine, pack);\n'
        '    pthread_attr_destroy(&attr);\n'
        '    if (create_rc != 0) {\n'
        '#else\n'
        '    if (pthread_create(thr, NULL, impl_thrd_routine, pack) != 0) {\n'
        '#endif\n'
        '        free(pack);\n'
        '        return thrd_error;\n'
        '    }'
    )
    assert old_thrd in s, 'threads_posix.c thrd_create anchor missing'
    p.write_text(s.replace(old_thrd, new_thrd, 1))

    # 2. src/gallium/auxiliary/gallivm/lp_bld_init_orc.cpp:
    #    - Let LLJITBuilderState auto-enable ObjectLinkingLayer (JITLink MachO_arm64) with CodeModel::Small + Reloc::PIC_
    #    - setPlatformSetUp(setUpInactivePlatform): disables UnwindInfoRegistrationPlugin (missing ___jitlink$libunwind_dso_base
    #      without MachOPlatform) and GenericLLVMIRPlatformSupport unsigned arm64 InitFn() calls
    #    - setSupportConcurrentCompilation(false) + 16 MiB helper pthread when caller stack < 8 MiB (Darwin libdispatch 512 KiB)
    #    - Route any llvm::Error to abort_with_reason(OS_REASON_DYLD, 0x4c56, msg, 0) for instant kernel console visibility
    #    - Explicit arm64-apple-darwin JIT triple + Kirin 9000C safe MCPU ("cortex-a78")
    #    - PAC xpaci strip on host->JIT mapped callbacks, ptrauth IA-0 sign on JIT->host function pointers
    p = mesa_dir / 'src/gallium/auxiliary/gallivm/lp_bld_init_orc.cpp'
    s = p.read_text()
    old_umem = '/* conflict with ObjectLinkingLayer.h */\n#include "util/u_memory.h"'
    new_umem = (
        '#if defined(__APPLE__) && defined(__aarch64__)\n'
        '#include <llvm/IR/IRBuilder.h>\n'
        '#include <llvm/IR/Intrinsics.h>\n'
        '#include <llvm/IR/IntrinsicsAArch64.h>\n'
        '#include <llvm/IR/Instructions.h>\n'
        '#include <llvm/IR/Module.h>\n'
        '#endif\n'
        '/* conflict with ObjectLinkingLayer.h */\n'
        '#include "util/u_memory.h"'
    )
    assert old_umem in s, 'lp_bld_init_orc.cpp u_memory.h anchor missing'
    s = s.replace(old_umem, new_umem, 1)

    old_jitlink = '/* else use old RTDyldObjectLinkingLayer (RuntimeDyld backend) */'
    new_jitlink = (
        '#if defined(__APPLE__) && defined(__aarch64__)\n'
        '#include <ptrauth.h>\n'
        '#include <pthread.h>\n'
        '#include <stdint.h>\n'
        'extern "C" void abort_with_reason(uint32_t reason_namespace, uint64_t reason_code,\n'
        '                                  const char *reason_string, uint64_t reason_flags)\n'
        '   __attribute__((weak_import));\n'
        'static inline void lp_darwin_orc_abort(llvm::Error err, const char *where) {\n'
        '   std::string msg = std::string("lavapipe-orc(") + (where ? where : "?") + "): " +\n'
        '                     llvm::toString(std::move(err));\n'
        '   fprintf(stderr, "%s\\n", msg.c_str());\n'
        '   if (abort_with_reason)\n'
        '      abort_with_reason(6u, 0x4c56ull, msg.c_str(), 0ull);\n'
        '   abort();\n'
        '}\n'
        'template <typename T>\n'
        'static inline T lp_darwin_unwrap_orc(llvm::Expected<T> &&val, const char *where) {\n'
        '   if (!val)\n'
        '      lp_darwin_orc_abort(val.takeError(), where);\n'
        '   return std::move(*val);\n'
        '}\n'
        'template <typename T>\n'
        'static inline T &lp_darwin_unwrap_orc(llvm::Expected<T &> &&val, const char *where) {\n'
        '   if (!val)\n'
        '      lp_darwin_orc_abort(val.takeError(), where);\n'
        '   return *val;\n'
        '}\n'
        'static inline void lp_darwin_check_orc(llvm::Error err, const char *where) {\n'
        '   if (err)\n'
        '      lp_darwin_orc_abort(std::move(err), where);\n'
        '}\n'
        '/* Strip arm64e PACIA/PACIB bits before any indirect call inside arm64 JIT shaders\n'
        ' * (e.g. fs_variant_linear2 calling elem->fetch, format unpack helpers, or coroutines):\n'
        ' * xpaci strips signed C callbacks cleanly and passes unsigned JIT pointers unchanged. */\n'
        'static inline void lp_darwin_strip_indirect_calls(LLVMModuleRef mod) {\n'
        '   llvm::Module *M = llvm::unwrap(mod);\n'
        '   if (!M)\n'
        '      return;\n'
        '   std::vector<llvm::CallBase *> indirect_calls;\n'
        '   for (llvm::Function &F : *M) {\n'
        '      for (llvm::BasicBlock &BB : F) {\n'
        '         for (llvm::Instruction &I : BB) {\n'
        '            if (auto *CB = llvm::dyn_cast<llvm::CallBase>(&I)) {\n'
        '               if (!CB->getCalledFunction() && !CB->isInlineAsm())\n'
        '                  indirect_calls.push_back(CB);\n'
        '            }\n'
        '         }\n'
        '      }\n'
        '   }\n'
        '   for (llvm::CallBase *CB : indirect_calls) {\n'
        '      llvm::Value *Callee = CB->getCalledOperand();\n'
        '      if (!Callee || !Callee->getType()->isPointerTy())\n'
        '         continue;\n'
        '      /* llvm.ptrauth.strip(key IA) -> XPACI; no inline asm (the JIT registers no MC asm parser,\n'
        '       * so inline asm made codegen report_fatal_error -> SIGABRT in WindowServer). */\n'
        '      llvm::IRBuilder<> B(CB);\n'
        '      llvm::Value *AsInt = B.CreatePtrToInt(Callee, B.getInt64Ty());\n'
        '      llvm::Value *StrippedInt = B.CreateIntrinsic(llvm::Intrinsic::ptrauth_strip, {},\n'
        '                                                   {AsInt, B.getInt32(0)});\n'
        '      llvm::Value *Stripped = B.CreateIntToPtr(StrippedInt, Callee->getType());\n'
        '      CB->setCalledOperand(Stripped);\n'
        '   }\n'
        '}\n'
        '#endif\n'
        '/* else use old RTDyldObjectLinkingLayer (RuntimeDyld backend) */'
    )
    assert old_jitlink in s, 'lp_bld_init_orc.cpp USE_JITLINK anchor missing'
    s = s.replace(old_jitlink, new_jitlink, 1)

    old_create_jd = '      JITDylib& tmp = ExitOnErr(jit->lljit->createJITDylib(name));'
    new_create_jd = (
        '#if defined(__APPLE__) && defined(__aarch64__)\n'
        '      JITDylib& tmp = lp_darwin_unwrap_orc(jit->lljit->createJITDylib(name), "createJITDylib");\n'
        '#else\n'
        '      JITDylib& tmp = ExitOnErr(jit->lljit->createJITDylib(name));\n'
        '#endif'
    )
    assert old_create_jd in s, 'lp_bld_init_orc.cpp create_jit_dylib anchor missing'
    s = s.replace(old_create_jd, new_create_jd, 1)

    old_add_ir = (
        '      ExitOnErr(get_instance()->lljit->addIRModule(\n'
        '         *::unwrap(jd), std::move(tsm)\n'
        '      ));'
    )
    new_add_ir = (
        '#if defined(__APPLE__) && defined(__aarch64__)\n'
        '      lp_darwin_check_orc(get_instance()->lljit->addIRModule(\n'
        '         *::unwrap(jd), std::move(tsm)\n'
        '      ), "addIRModule");\n'
        '#else\n'
        '      ExitOnErr(get_instance()->lljit->addIRModule(\n'
        '         *::unwrap(jd), std::move(tsm)\n'
        '      ));\n'
        '#endif'
    )
    assert old_add_ir in s, 'lp_bld_init_orc.cpp add_ir_module_to_jd anchor missing'
    s = s.replace(old_add_ir, new_add_ir, 1)

    old_map = '      map[name] = ExecutorSymbolDef(ExecutorAddr::fromPtr(addr), JITSymbolFlags::Exported);'
    new_map = (
        '#if defined(__APPLE__) && __has_feature(ptrauth_calls)\n'
        '      if (addr) __asm__("xpaci %0" : "+r"(addr));\n'
        '#endif\n'
        '      map[name] = ExecutorSymbolDef(ExecutorAddr::fromPtr(addr), JITSymbolFlags::Exported);'
    )
    assert old_map in s, 'lp_bld_init_orc.cpp add_mapping_to_jd anchor missing'
    s = s.replace(old_map, new_map, 1)

    old_lookup = (
        '   static void *lookup_in_jd(\n'
        '         const char *func_name,\n'
        '         LLVMOrcJITDylibRef jd,\n'
        '         llvm::ObjectCache *objcache) {\n'
        '      using llvm::orc::JITDylib;\n'
        '      using llvm::JITEvaluatedSymbol;\n'
        '      using llvm::orc::ExecutorAddr;\n'
        '      JITDylib* JD = ::unwrap(jd);\n'
        '      LPJit* jit = get_instance();\n'
        '      auto &ircl = jit->lljit->getIRCompileLayer();\n'
        '      auto &irc = ircl.getCompiler();\n'
        '      auto &sc = dynamic_cast<llvm::orc::SimpleCompiler &>(irc);\n'
        '      jit->lookup_mutex.lock();\n'
        '      sc.setObjectCache(objcache);\n'
        '      auto func = ExitOnErr(jit->lljit->lookup(*JD, func_name));\n'
        '      jit->lookup_mutex.unlock();\n'
        '#if LLVM_VERSION_MAJOR >= 15\n'
        '      return func.toPtr<void *>();\n'
        '#else\n'
        '      return (void *)(func.getAddress());\n'
        '#endif\n'
        '   }'
    )
    new_lookup = (
        '   static void *lookup_in_jd_impl(\n'
        '         const char *func_name,\n'
        '         LLVMOrcJITDylibRef jd,\n'
        '         llvm::ObjectCache *objcache) {\n'
        '      using llvm::orc::JITDylib;\n'
        '      using llvm::orc::ExecutorAddr;\n'
        '      JITDylib* JD = ::unwrap(jd);\n'
        '      LPJit* jit = get_instance();\n'
        '      auto &ircl = jit->lljit->getIRCompileLayer();\n'
        '      auto &irc = ircl.getCompiler();\n'
        '      auto &sc = static_cast<llvm::orc::SimpleCompiler &>(irc);\n'
        '      jit->lookup_mutex.lock();\n'
        '      sc.setObjectCache(objcache);\n'
        '#if defined(__APPLE__) && defined(__aarch64__)\n'
        '      auto func = lp_darwin_unwrap_orc(jit->lljit->lookup(*JD, func_name), func_name);\n'
        '#else\n'
        '      auto func = ExitOnErr(jit->lljit->lookup(*JD, func_name));\n'
        '#endif\n'
        '      jit->lookup_mutex.unlock();\n'
        '      return func.toPtr<void *>();\n'
        '   }\n'
        '\n'
        '   static void *lookup_in_jd(\n'
        '         const char *func_name,\n'
        '         LLVMOrcJITDylibRef jd,\n'
        '         llvm::ObjectCache *objcache) {\n'
        '#if defined(__APPLE__) && defined(__aarch64__)\n'
        '      if (pthread_get_stacksize_np(pthread_self()) < (8u << 20)) {\n'
        '         struct LookupCtx {\n'
        '            const char *fn;\n'
        '            LLVMOrcJITDylibRef jd;\n'
        '            llvm::ObjectCache *oc;\n'
        '            void *out;\n'
        '         } ctx = { func_name, jd, objcache, nullptr };\n'
        '         pthread_attr_t attr;\n'
        '         pthread_attr_init(&attr);\n'
        '         pthread_attr_setstacksize(&attr, 16u << 20);\n'
        '         pthread_t worker;\n'
        '         auto entry = +[](void *arg) -> void * {\n'
        '            auto *c = static_cast<LookupCtx *>(arg);\n'
        '            c->out = lookup_in_jd_impl(c->fn, c->jd, c->oc);\n'
        '            return nullptr;\n'
        '         };\n'
        '         int rc = pthread_create(&worker, &attr, entry, &ctx);\n'
        '         pthread_attr_destroy(&attr);\n'
        '         if (rc == 0) {\n'
        '            pthread_join(worker, nullptr);\n'
        '            return ctx.out;\n'
        '         }\n'
        '      }\n'
        '#endif\n'
        '      return lookup_in_jd_impl(func_name, jd, objcache);\n'
        '   }'
    )
    assert old_lookup in s, 'lp_bld_init_orc.cpp lookup_in_jd anchor missing'
    s = s.replace(old_lookup, new_lookup, 1)

    old_remove_jd = '      ExitOnErr(es.removeJITDylib(* ::unwrap(jd)));'
    new_remove_jd = (
        '#if defined(__APPLE__) && defined(__aarch64__)\n'
        '      lp_darwin_check_orc(es.removeJITDylib(* ::unwrap(jd)), "removeJITDylib");\n'
        '#else\n'
        '      ExitOnErr(es.removeJITDylib(* ::unwrap(jd)));\n'
        '#endif'
    )
    assert old_remove_jd in s, 'lp_bld_init_orc.cpp remove_jd anchor missing'
    s = s.replace(old_remove_jd, new_remove_jd, 1)

    old_atexit = (
        '   static void init_lpjit() {\n'
        '      jit = new LPJit;\n'
        '      std::atexit(lpjit_exit);\n'
        '   }'
    )
    new_atexit = (
        '   static void init_lpjit() {\n'
        '      jit = new LPJit;\n'
        '#ifndef __APPLE__\n'
        '      std::atexit(lpjit_exit);\n'
        '#endif\n'
        '   }'
    )
    assert old_atexit in s, 'lp_bld_init_orc.cpp init_lpjit anchor missing'
    s = s.replace(old_atexit, new_atexit, 1)

    old_mod_xform = (
        '   lp_passmgr_dispose(mgr);\n'
        '   return LLVMErrorSuccess;'
    )
    new_mod_xform = (
        '   lp_passmgr_dispose(mgr);\n'
        '#if defined(__APPLE__) && defined(__aarch64__)\n'
        '   lp_darwin_strip_indirect_calls(mod);\n'
        '#endif\n'
        '   return LLVMErrorSuccess;'
    )
    assert old_mod_xform in s, 'lp_bld_init_orc.cpp module_transform anchor missing'
    s = s.replace(old_mod_xform, new_mod_xform, 1)

    old_lljit_ctor = (
        '   tm_unique = ExitOnErr(JTMB.createTargetMachine());\n'
        '   tm = wrap(tm_unique.get());\n'
        '\n'
        '   /* Create an LLJIT instance with an ObjectLinkingLayer (JITLINK)\n'
        '    * or RuntimeDyld as the base layer.\n'
        '    * intel & perf listeners are not supported by ObjectLinkingLayer yet\n'
        '    */\n'
        '   lljit = ExitOnErr(\n'
        '      LLJITBuilder()\n'
        '         .setJITTargetMachineBuilder(std::move(JTMB))'
    )
    new_lljit_ctor = (
        '#if defined(__APPLE__) && defined(__aarch64__)\n'
        '   tm_unique = lp_darwin_unwrap_orc(JTMB.createTargetMachine(), "createTargetMachine");\n'
        '   tm = wrap(tm_unique.get());\n'
        '   lljit = lp_darwin_unwrap_orc(\n'
        '      LLJITBuilder()\n'
        '         .setJITTargetMachineBuilder(std::move(JTMB))\n'
        '         .setPlatformSetUp(llvm::orc::setUpInactivePlatform)\n'
        '         .setSupportConcurrentCompilation(false)\n'
        '         .create(),\n'
        '      "LLJITBuilder::create");\n'
        '   if (false)\n'
        '#endif\n'
        '   {\n'
        '   tm_unique = ExitOnErr(JTMB.createTargetMachine());\n'
        '   tm = wrap(tm_unique.get());\n'
        '   lljit = ExitOnErr(\n'
        '      LLJITBuilder()\n'
        '         .setJITTargetMachineBuilder(std::move(JTMB))'
    )
    assert old_lljit_ctor in s, 'lp_bld_init_orc.cpp LLJITBuilder anchor missing'
    s = s.replace(old_lljit_ctor, new_lljit_ctor, 1)

    old_lljit_end = (
        '         .create());\n'
        '\n'
        '   LLVMOrcIRTransformLayerRef TL = wrap(&lljit->getIRTransformLayer());'
    )
    new_lljit_end = (
        '         .create());\n'
        '   }\n'
        '\n'
        '   LLVMOrcIRTransformLayerRef TL = wrap(&lljit->getIRTransformLayer());'
    )
    assert old_lljit_end in s, 'lp_bld_init_orc.cpp LLJITBuilder.create() end anchor missing'
    s = s.replace(old_lljit_end, new_lljit_end, 1)

    old_triple = '   JITTargetMachineBuilder JTMB((Triple(sys::getProcessTriple())));'
    new_triple = (
        '#if defined(__APPLE__) && defined(__aarch64__)\n'
        '   JITTargetMachineBuilder JTMB((Triple("arm64-apple-darwin")));\n'
        '#else\n'
        '   JITTargetMachineBuilder JTMB((Triple(sys::getProcessTriple())));\n'
        '#endif'
    )
    assert old_triple in s, 'lp_bld_init_orc.cpp JTMB Triple anchor missing'
    s = s.replace(old_triple, new_triple, 1)

    old_mcpu = '   JTMB.setCPU(MCPU);'
    new_mcpu = (
        '#if defined(__APPLE__) && defined(__aarch64__)\n'
        '   /* Kirin 9000C (TaiShan V120 + Cortex-A510): full ARMv8.2/8.4 NEON+FP16+DotProd, no Apple AMX/SME/BF16 */\n'
        '   MCPU = "cortex-a78";\n'
        '   JTMB.setCodeModel(CodeModel::Small);\n'
        '   JTMB.setRelocationModel(Reloc::PIC_);\n'
        '#endif\n'
        '   JTMB.setCPU(MCPU);'
    )
    assert old_mcpu in s, 'lp_bld_init_orc.cpp setCPU anchor missing'
    s = s.replace(old_mcpu, new_mcpu, 1)

    old_mattrs = '   lp_build_fill_mattrs(MAttrs);'
    new_mattrs = (
        '#if defined(__APPLE__) && defined(__aarch64__)\n'
        '   MAttrs.push_back("+pauth");\n'
        '#else\n'
        '   lp_build_fill_mattrs(MAttrs);\n'
        '#endif'
    )
    assert old_mattrs in s, 'lp_bld_init_orc.cpp fill_mattrs anchor missing'
    s = s.replace(old_mattrs, new_mattrs, 1)

    old_ret = (
        '   return pointer_to_func(\n'
        '      LPJit::lookup_in_jd(func_name, gallivm->_per_module_jd, objcache));'
    )
    new_ret = (
        '   void *raw_jit_fn = LPJit::lookup_in_jd(func_name, gallivm->_per_module_jd, objcache);\n'
        '#if defined(__APPLE__) && __has_feature(ptrauth_calls)\n'
        '   if (raw_jit_fn) raw_jit_fn = ptrauth_sign_unauthenticated(raw_jit_fn, ptrauth_key_function_pointer, 0);\n'
        '#endif\n'
        '   return pointer_to_func(raw_jit_fn);'
    )
    assert old_ret in s, 'lp_bld_init_orc.cpp gallivm_jit_function anchor missing'
    s = s.replace(old_ret, new_ret, 1)
    p.write_text(s)

    # 3. src/gallium/frontends/lavapipe/lvp_device.c:
    #    - Export standalone loader entrypoint vkGetInstanceProcAddr (metal2vulkan dlopens ICD directly)
    #    - Initialize total_size fallback in lvp_GetPhysicalDeviceMemoryProperties for strict sandboxes
    #    - Advertise VK_EXT_image_drm_format_modifier (DRM_FORMAT_MOD_LINEAR = 0) on Darwin for IOSurface rowPitch
    #    - Advertise VK_TIME_DOMAIN_CLOCK_MONOTONIC_RAW_EXT in lvp_time_domains (metal2vulkan's macOS HOST_DOMAIN)
    p = mesa_dir / 'src/gallium/frontends/lavapipe/lvp_device.c'
    s = (
        '#ifdef __APPLE__\n'
        '#include <time.h>\n'
        '#ifndef CLOCK_MONOTONIC_RAW\n'
        '#define CLOCK_MONOTONIC_RAW 4\n'
        '#endif\n'
        '#endif\n'
    ) + p.read_text()
    old_mem = '   VkDeviceSize low_size = 3ULL*1024*1024*1024;\n   VkDeviceSize total_size;\n   os_get_total_physical_memory(&total_size);'
    new_mem = (
        '   VkDeviceSize low_size = 4ULL*1024*1024*1024;\n'
        '   VkDeviceSize total_size = low_size;\n'
        '   if (!os_get_total_physical_memory(&total_size) || total_size == 0)\n'
        '      total_size = low_size;'
    )
    assert old_mem in s, 'lvp_device.c total_size anchor missing'
    s = s.replace(old_mem, new_mem, 1)

    old_td = (
        'static const VkTimeDomainEXT lvp_time_domains[] = {\n'
        '        VK_TIME_DOMAIN_DEVICE_EXT,\n'
        '        VK_TIME_DOMAIN_CLOCK_MONOTONIC_EXT,\n'
        '};'
    )
    new_td = (
        'static const VkTimeDomainEXT lvp_time_domains[] = {\n'
        '        VK_TIME_DOMAIN_DEVICE_EXT,\n'
        '        VK_TIME_DOMAIN_CLOCK_MONOTONIC_EXT,\n'
        '#ifdef CLOCK_MONOTONIC_RAW\n'
        '        VK_TIME_DOMAIN_CLOCK_MONOTONIC_RAW_EXT,\n'
        '#endif\n'
        '};'
    )
    assert old_td in s, 'lvp_device.c lvp_time_domains anchor missing'
    s = s.replace(old_td, new_td, 1)

    old_cal = (
        'VKAPI_ATTR VkResult VKAPI_CALL lvp_GetCalibratedTimestampsEXT(\n'
        '   VkDevice device,\n'
        '   uint32_t timestampCount,\n'
        '   const VkCalibratedTimestampInfoEXT *pTimestampInfos,\n'
        '   uint64_t *pTimestamps,\n'
        '   uint64_t *pMaxDeviation)\n'
        '{\n'
        '   *pMaxDeviation = 1;\n\n'
        '   uint64_t now = os_time_get_nano();\n'
        '   for (unsigned i = 0; i < timestampCount; i++) {\n'
        '      pTimestamps[i] = now;\n'
        '   }\n'
        '   return VK_SUCCESS;\n'
        '}'
    )
    new_cal = (
        'VKAPI_ATTR VkResult VKAPI_CALL lvp_GetCalibratedTimestampsEXT(\n'
        '   VkDevice device,\n'
        '   uint32_t timestampCount,\n'
        '   const VkCalibratedTimestampInfoEXT *pTimestampInfos,\n'
        '   uint64_t *pTimestamps,\n'
        '   uint64_t *pMaxDeviation)\n'
        '{\n'
        '   *pMaxDeviation = 1;\n\n'
        '   uint64_t now = os_time_get_nano();\n'
        '   uint64_t raw_now = now;\n'
        '#ifdef CLOCK_MONOTONIC_RAW\n'
        '   struct timespec raw_ts;\n'
        '   if (clock_gettime(CLOCK_MONOTONIC_RAW, &raw_ts) == 0)\n'
        '      raw_now = (uint64_t)raw_ts.tv_sec * 1000000000ULL + (uint64_t)raw_ts.tv_nsec;\n'
        '#endif\n'
        '   for (unsigned i = 0; i < timestampCount; i++) {\n'
        '#ifdef CLOCK_MONOTONIC_RAW\n'
        '      if (pTimestampInfos && pTimestampInfos[i].timeDomain == VK_TIME_DOMAIN_CLOCK_MONOTONIC_RAW_EXT) {\n'
        '         pTimestamps[i] = raw_now;\n'
        '         continue;\n'
        '      }\n'
        '#endif\n'
        '      pTimestamps[i] = now;\n'
        '   }\n'
        '   return VK_SUCCESS;\n'
        '}'
    )
    assert old_cal in s, 'lvp_device.c lvp_GetCalibratedTimestampsEXT anchor missing'
    s = s.replace(old_cal, new_cal, 1)

    old_ext = '   device->snorm_blend = debug_get_bool_option("LVP_SNORM_BLEND", false);'
    new_ext = (
        '#ifdef __APPLE__\n'
        '   device->vk.supported_extensions.EXT_image_drm_format_modifier = true;\n'
        '#endif\n'
        '   device->snorm_blend = debug_get_bool_option("LVP_SNORM_BLEND", false);'
    )
    assert old_ext in s, 'lvp_device.c snorm_blend anchor missing'
    s = s.replace(old_ext, new_ext, 1)

    old_icd = (
        'PUBLIC\n'
        'VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL vk_icdGetInstanceProcAddr(\n'
        '   VkInstance                                  instance,\n'
        '   const char*                                 pName)\n'
        '{\n'
        '   return lvp_GetInstanceProcAddr(instance, pName);\n'
        '}'
    )
    new_icd = old_icd + (
        '\n\n#ifdef __APPLE__\n'
        'PUBLIC\n'
        'VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL vkGetInstanceProcAddr(\n'
        '   VkInstance                                  instance,\n'
        '   const char*                                 pName)\n'
        '{\n'
        '   return lvp_GetInstanceProcAddr(instance, pName);\n'
        '}\n'
        '#endif\n'
    )
    assert old_icd in s, 'lvp_device.c vk_icdGetInstanceProcAddr anchor missing'
    s = s.replace(old_icd, new_icd, 1)
    p.write_text(s)

    # 4. src/gallium/frontends/lavapipe/lvp_formats.c: DRM_FORMAT_MOD_LINEAR (0) on Darwin
    p = mesa_dir / 'src/gallium/frontends/lavapipe/lvp_formats.c'
    s = p.read_text()
    s = ('#ifndef DRM_FORMAT_MOD_LINEAR\n#define DRM_FORMAT_MOD_LINEAR 0ULL\n#endif\n') + s
    s = s.replace('#if DETECT_OS_LINUX\n   pProperties->drmFormatModifier = DRM_FORMAT_MOD_LINEAR;',
                  '#if DETECT_OS_LINUX || DETECT_OS_APPLE\n   pProperties->drmFormatModifier = DRM_FORMAT_MOD_LINEAR;')
    p.write_text(s)

    # 5. src/gallium/frontends/lavapipe/lvp_image.c: explicit DRM_FORMAT_MOD_LINEAR stride layout on Darwin
    p = mesa_dir / 'src/gallium/frontends/lavapipe/lvp_image.c'
    s = p.read_text()
    s = ('#ifndef DRM_FORMAT_MOD_LINEAR\n#define DRM_FORMAT_MOD_LINEAR 0ULL\n#endif\n') + s
    s = s.replace(
        '#ifdef HAVE_LIBDRM\n   bool android_surface = false;',
        '#if defined(HAVE_LIBDRM) || defined(__APPLE__)\n   bool android_surface = false;'
    )
    s = s.replace(
        '#ifdef HAVE_LIBDRM\n      if (android_surface || (modinfo && pCreateInfo->tiling == VK_IMAGE_TILING_DRM_FORMAT_MODIFIER_EXT)) {',
        '#if defined(HAVE_LIBDRM) || defined(__APPLE__)\n      if (android_surface || (modinfo && pCreateInfo->tiling == VK_IMAGE_TILING_DRM_FORMAT_MODIFIER_EXT)) {'
    )
    p.write_text(s)

    # 6. src/gallium/drivers/llvmpipe/lp_texture.c: linear modifier queries on Darwin
    p = mesa_dir / 'src/gallium/drivers/llvmpipe/lp_texture.c'
    s = p.read_text()
    s = (
        '#ifndef DRM_FORMAT_MOD_LINEAR\n#define DRM_FORMAT_MOD_LINEAR 0ULL\n#endif\n'
        '#ifndef DRM_FORMAT_MOD_INVALID\n#define DRM_FORMAT_MOD_INVALID ((1ULL << 56) - 1)\n#endif\n'
    ) + s
    s = s.replace(
        '#if defined(HAVE_LIBDRM) && defined(HAVE_LINUX_UDMABUF_H)\nstatic struct pipe_resource *\nllvmpipe_resource_create_with_modifiers',
        '#if (defined(HAVE_LIBDRM) && defined(HAVE_LINUX_UDMABUF_H)) || defined(__APPLE__)\nstatic struct pipe_resource *\nllvmpipe_resource_create_with_modifiers'
    )
    s = s.replace(
        '#if defined(HAVE_LIBDRM) && defined(HAVE_LINUX_UDMABUF_H)\nstatic void\nllvmpipe_query_dmabuf_modifiers',
        '#if (defined(HAVE_LIBDRM) && defined(HAVE_LINUX_UDMABUF_H)) || defined(__APPLE__)\nstatic void\nllvmpipe_query_dmabuf_modifiers'
    )
    s = s.replace(
        '#if defined(HAVE_LIBDRM) && defined(HAVE_LINUX_UDMABUF_H)\n   screen->query_dmabuf_modifiers = llvmpipe_query_dmabuf_modifiers;',
        '#if (defined(HAVE_LIBDRM) && defined(HAVE_LINUX_UDMABUF_H)) || defined(__APPLE__)\n   screen->query_dmabuf_modifiers = llvmpipe_query_dmabuf_modifiers;'
    )
    p.write_text(s)

    # 7. src/gallium/targets/lavapipe/meson.build:
    #    CRITICAL on macOS: WindowServer already loads Apple's internal libLLVM.dylib in the dyld shared cache.
    #    Without -exported_symbols_list, libvulkan_lvp.dylib exports ~28,700 weak_def llvm::* functions and 759
    #    __ZTVN4llvm* vtables with BIND_SPECIAL_DYLIB_WEAK_LOOKUP (-3), causing dyld to coalesce our LLVM 21.1.8
    #    PassManager/vtable symbols onto Apple's incompatible LLVM and fault with EXC_ARM_PAC_FAIL (blraa x8, x16)!
    exports_file = mesa_dir / 'src/gallium/targets/lavapipe/darwin_lvp.exports'
    exports_file.write_text('_vk_icdGetInstanceProcAddr\n_vkGetInstanceProcAddr\n')
    p = mesa_dir / 'src/gallium/targets/lavapipe/meson.build'
    s = p.read_text()
    old_link_args = '  link_args : [ld_args_bsymbolic, ld_args_gc_sections],'
    new_link_args = "  link_args : [ld_args_bsymbolic, ld_args_gc_sections, '-Wl,-exported_symbols_list,' + (meson.current_source_dir() / 'darwin_lvp.exports')],"
    assert old_link_args in s, 'lavapipe target meson.build link_args anchor missing'
    p.write_text(s.replace(old_link_args, new_link_args, 1))

    marker.write_text(STAMP_VERSION + '\n')
    log('Patched Mesa lavapipe/llvmpipe for Darwin arm64e + Kirin 9000C + isolated LLVM symbols.')


def build_lavapipe(uni_root: Path, llvm_dir: Path, sdk: str) -> Path:
    mesa_src = uni_root / '.cache/mesa-lvp-work'
    if not (mesa_src / '.git').exists():
        mesa_src.mkdir(parents=True, exist_ok=True)
        run(['git', 'init', '-q', mesa_src])
        try:
            run(['git', '-C', mesa_src, 'fetch', '--depth=1', MESA_MIRROR, MESA_COMMIT])
        except subprocess.CalledProcessError:
            run(['git', '-C', mesa_src, 'fetch', '--depth=1', MESA_UPSTREAM, MESA_COMMIT])
        run(['git', '-C', mesa_src, 'checkout', '--detach', 'FETCH_HEAD'])
    patch_mesa_for_darwin_arm64e_lavapipe(mesa_src)

    # Ensure build-adreno-metal-plugin.py sees Vulkan headers at .cache/mesa-work/include
    vulkan_inc_dst = uni_root / '.cache/mesa-work/include'
    if not (vulkan_inc_dst / 'vulkan/vulkan_core.h').is_file():
        vulkan_inc_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(mesa_src / 'include', vulkan_inc_dst, dirs_exist_ok=True)

    venv = uni_root / '.cache/mesa-venv'
    if not (venv / 'bin/meson').is_file():
        run([sys.executable, '-m', 'venv', venv])
        run([venv / 'bin/python', '-m', 'pip', 'install', '-r', uni_root / 'scripts/requirements-adreno-compiler.txt'])

    tools_bin = uni_root / '.cache/mesa-tools/bin'
    tools_bin.mkdir(parents=True, exist_ok=True)
    for cand in ('/opt/homebrew/opt/bison/bin/bison', '/usr/local/opt/bison/bin/bison', shutil.which('bison') or ''):
        if cand and Path(cand).is_file():
            ver = re.search(r'\b(\d+)\.(\d+)', capture([cand, '--version']))
            if ver and tuple(map(int, ver.groups())) >= (3, 7):
                bison_link = tools_bin / 'bison'
                bison_link.unlink(missing_ok=True)
                bison_link.symlink_to(Path(cand).resolve())
                break
    else:
        raise SystemExit('FATAL: Bison >= 3.7 not found')

    find = lambda tool: capture(['xcrun', '--sdk', 'macosx', '--find', tool])
    base_flags = ['-target', 'arm64e-apple-macos27.0', '-isysroot', sdk, '-fstack-protector-strong']
    c_flags = [*base_flags, '-fvisibility=hidden']
    cpp_flags = [*base_flags, '-fvisibility=hidden', '-fvisibility-inlines-hidden']
    out_dir = uni_root / 'build/mesa-lvp-macos27'
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    cross = uni_root / 'build/mesa-lvp-macos27.cross'
    cross.write_text(
        '[binaries]\n'
        f"c = {find('clang')!r}\n"
        f"cpp = {find('clang++')!r}\n"
        f"objc = {find('clang')!r}\n"
        f"ar = {find('ar')!r}\n"
        f"strip = {find('strip')!r}\n"
        f"llvm-config = {str(llvm_dir / 'bin/llvm-config')!r}\n"
        "pkg-config = '/usr/bin/false'\n"
        "[host_machine]\nsystem = 'darwin'\ncpu_family = 'aarch64'\ncpu = 'arm64'\nendian = 'little'\n"
        "[properties]\nneeds_exe_wrapper = true\n"
        "[built-in options]\n"
        f"c_args = {c_flags!r}\n"
        f"cpp_args = {cpp_flags!r}\n"
        f"objc_args = {c_flags!r}\n"
        f"c_link_args = {base_flags!r}\n"
        f"cpp_link_args = {base_flags!r}\n"
        f"objc_link_args = {base_flags!r}\n"
    )

    env = dict(os.environ)
    env['PATH'] = f"{tools_bin}:{venv / 'bin'}:{env.get('PATH', '')}"
    env.update(CC=find('clang'), CXX=find('clang++'), CFLAGS='', CXXFLAGS='', CPPFLAGS='', LDFLAGS='')

    options = [
        '-Dgallium-drivers=',
        '-Dvulkan-drivers=swrast',
        '-Dllvm=enabled',
        '-Dshared-llvm=disabled',
        '-Dllvm-orcjit=true',
        '-Dplatforms=',
        '-Dglx=disabled',
        '-Degl=disabled',
        '-Dgbm=disabled',
        '-Dopengl=false',
        '-Dgles1=disabled',
        '-Dgles2=disabled',
        '-Dshared-glapi=disabled',
        '-Dxmlconfig=disabled',
        '-Dshader-cache=enabled',
        '-Dtools=',
        '-Dbuild-tests=false',
        '-Dvideo-codecs=',
        '-Dvulkan-layers=',
        '-Dlibunwind=disabled',
        '-Dlmsensors=disabled',
        '-Dvalgrind=disabled',
        '-Dexpat=disabled',
        '-Dzstd=disabled',
        '-Dbuildtype=release',
        '-Db_ndebug=true',
    ]
    meson = venv / 'bin/meson'
    if (out_dir / 'build.ninja').is_file():
        shutil.rmtree(out_dir)
    run([meson, 'setup', out_dir, mesa_src, '--wrap-mode=nodownload', '--cross-file', cross, *options], env=env)
    run(['ninja', '-C', out_dir], env=env)

    lvp_dylib = out_dir / 'src/gallium/targets/lavapipe/libvulkan_lvp.dylib'
    if not lvp_dylib.is_file():
        raise SystemExit(f'FATAL: built lavapipe dylib missing at {lvp_dylib}')

    syms = capture(['nm', '-gU', lvp_dylib])
    for req in ('_vk_icdGetInstanceProcAddr', '_vkGetInstanceProcAddr'):
        if f' T {req}' not in syms:
            raise SystemExit(f'FATAL: {lvp_dylib} does not export {req}')

    # Stage at the exact path build-adreno-metal-plugin.py expects for --target macos27
    tu_dst = uni_root / 'build/mesa-tu-macos27/src/freedreno/vulkan/libvulkan_freedreno.dylib'
    tu_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(lvp_dylib, tu_dst)
    (uni_root / 'build/mesa-tu-macos27/builtin-build-profile.json').write_text(json.dumps({
        'driver': 'lavapipe-llvmpipe-arm64e',
        'mesa_revision': MESA_COMMIT,
        'stamp': STAMP_VERSION,
    }, indent=2) + '\n')
    log(f'Built arm64e lavapipe CPU Vulkan ICD: {tu_dst} ({tu_dst.stat().st_size} bytes)')
    return tu_dst


def audit_dylib_imports(dylib: Path):
    """Ensure lavapipe dylib exports ONLY Vulkan ICD entrypoints, has ZERO weak-coalesced llvm::* imports,
    and has ZERO unresolved non-weak flat-namespace imports."""
    exported = [line.split()[-1] for line in capture(['nm', '-gU', dylib]).splitlines() if line.strip()]
    allowed_exports = {'_vk_icdGetInstanceProcAddr', '_vkGetInstanceProcAddr'}
    leaked_exports = [s for s in exported if s not in allowed_exports]
    if leaked_exports:
        raise SystemExit(
            f'FATAL: {dylib.name} leaked {len(leaked_exports)} global symbols (risk of dyld LLVM ODR collision):\n'
            + '\n'.join(leaked_exports[:30])
        )

    data = dylib.read_bytes()
    ncmds = struct.unpack_from('<I', data, 16)[0]
    at, fix_off = 32, None
    for _ in range(ncmds):
        cmd, sz = struct.unpack_from('<II', data, at)
        if cmd == 0x80000034:  # LC_DYLD_CHAINED_FIXUPS
            fix_off = struct.unpack_from('<I', data, at + 8)[0]
        at += sz
    if fix_off is None:
        raise SystemExit(f'FATAL: {dylib.name} has no LC_DYLD_CHAINED_FIXUPS')

    _, _, imp_off, sym_off, imp_cnt, imp_fmt, _ = struct.unpack_from('<7I', data, fix_off)
    ord_bits = {1: 8, 2: 8, 3: 16}[imp_fmt]
    mask = (1 << ord_bits) - 1
    weak_lookup_ord = mask - 2  # BIND_SPECIAL_DYLIB_WEAK_LOOKUP (-3)
    flat_lookup_ord = mask - 1  # BIND_SPECIAL_DYLIB_FLAT_LOOKUP (-2)

    bad_weak_coal = []
    bad_flat = []
    for i in range(imp_cnt):
        if imp_fmt == 3:
            w0, _ = struct.unpack_from('<QQ', data, fix_off + imp_off + i * 16)
            lib_ord = w0 & mask
            weak = (w0 >> 16) & 1
            noff = (w0 >> 32) & 0xffffffff
        elif imp_fmt == 2:
            w0, _ = struct.unpack_from('<II', data, fix_off + imp_off + i * 8)
            lib_ord = w0 & mask
            weak = (w0 >> 8) & 1
            noff = (w0 >> 9) & 0x7fffff
        else:
            w0 = struct.unpack_from('<I', data, fix_off + imp_off + i * 4)[0]
            lib_ord = w0 & mask
            weak = (w0 >> 8) & 1
            noff = (w0 >> 9) & 0x7fffff
        end = data.index(b'\0', fix_off + sym_off + noff)
        sym = data[fix_off + sym_off + noff:end].decode(errors='replace')
        if lib_ord == weak_lookup_ord and 'llvm' in sym:
            bad_weak_coal.append(sym)
        if lib_ord == flat_lookup_ord and not weak:
            bad_flat.append(sym)

    if bad_weak_coal:
        raise SystemExit(
            f'FATAL: {dylib.name} still has {len(bad_weak_coal)} BIND_SPECIAL_DYLIB_WEAK_LOOKUP llvm::* symbols:\n'
            + '\n'.join(bad_weak_coal[:30])
        )
    if bad_flat:
        raise SystemExit(
            f'FATAL: {dylib.name} has {len(bad_flat)} non-weak BIND_SPECIAL_DYLIB_FLAT_LOOKUP symbols:\n'
            + '\n'.join(bad_flat[:30])
        )
    log(f'Import/export hygiene audit PASSED for {dylib.name} '
        f'(exports={sorted(exported)}, 0 llvm weak-coalesce imports, 0 non-weak flat imports).')


L420X_PLUGIN_DIAG = r'''
/* l420x-diag: render-server crash/exit reporter. Streams over the GPU marker channel (kernel log lines
 * "l420x-gpu: [WindowServer] ..."): fatal signal + backtrace (image+offset), abort/crash annotations
 * (__crash_info message/message2 of every image), uncaught NSException, exit() caller, and stderr lines. */
#include <signal.h>
#include <execinfo.h>
#include <mach-o/dyld.h>
#include <mach-o/getsect.h>
static Gpu *gL420xDiagGpu;
static volatile int gL420xDiagLines;
static int gL420xDiagStderr = -1;
static void l420xDiagLine(const char *text) {
    if (!gL420xDiagGpu || !text || gL420xDiagLines >= 160) return;
    gL420xDiagLines = gL420xDiagLines + 1;
    char buf[64];
    size_t n = 0;
    for (const char *p = text; *p && n < 62; ++p) {
        const unsigned char c = (unsigned char)*p;
        buf[n++] = (c >= 0x20 && c < 0x7f) ? (char)c : ' ';
    }
    buf[n] = 0;
    if (n) streamText(*gL420xDiagGpu, buf);
}
static void l420xDiagLong(const char *tag, const char *text) {
    if (!text) return;
    char line[64];
    const size_t length = strlen(text);
    for (size_t at = 0, part = 0; at < length && part < 6; at += 54, ++part) {
        snprintf(line, sizeof line, "%s%u %.54s", tag, (unsigned)part, text + at);
        l420xDiagLine(line);
    }
}
static void l420xDiagBacktrace(const char *tag) {
    void *frames[40];
    const int count = backtrace(frames, 40);
    char line[96];
    for (int i = 1; i < count; ++i) {
        void *pc = ptrauth_strip(frames[i], ptrauth_key_return_address);
        Dl_info info = {};
        if (dladdr(pc, &info) && info.dli_fname) {
            const char *base = strrchr(info.dli_fname, '/');
            base = base ? base + 1 : info.dli_fname;
            snprintf(line, sizeof line, "%s%d %.18s+%lx %.24s", tag, i, base,
                     (unsigned long)((uintptr_t)pc - (uintptr_t)info.dli_fbase), info.dli_sname ? info.dli_sname : "");
        } else {
            snprintf(line, sizeof line, "%s%d %p", tag, i, pc);
        }
        l420xDiagLine(line);
    }
}
static void l420xDiagAnnotations() {
    const uint32_t images = _dyld_image_count();
    for (uint32_t i = 0; i < images; ++i) {
        const struct mach_header_64 *header = (const struct mach_header_64 *)_dyld_get_image_header(i);
        if (!header) continue;
        unsigned long size = 0;
        const uint8_t *section = getsectiondata(header, "__DATA", "__crash_info", &size);
        if (!section || size < 40) continue;
        const uint64_t version = *(const uint64_t *)section;
        const char *message = *(const char *const *)(section + 8);
        const char *message2 = *(const char *const *)(section + 32);
        if (version == 0 || (!message && !message2)) continue;
        const char *name = _dyld_get_image_name(i);
        const char *base = name ? strrchr(name, '/') : nullptr;
        char line[64];
        snprintf(line, sizeof line, "crashinfo %.40s", base ? base + 1 : (name ? name : "?"));
        l420xDiagLine(line);
        if (message) l420xDiagLong("msg", message);
        if (message2) l420xDiagLong("msg2-", message2);
    }
}
static void l420xDiagSignal(int sig, siginfo_t *info, void *) {
    char line[64];
    snprintf(line, sizeof line, "FATAL SIG%d code=%d addr=%p", sig, info ? info->si_code : 0, info ? info->si_addr : nullptr);
    l420xDiagLine(line);
    l420xDiagAnnotations();
    l420xDiagBacktrace("bt");
    usleep(600000);
    signal(sig, SIG_DFL);
    raise(sig);
}
static void *l420xDiagStderrPump(void *arg) {
    pthread_setname_np("l420x-diag-stderr");
    const int fd = (int)(intptr_t)arg;
    char chunk[512], line[256];
    size_t used = 0;
    for (;;) {
        const ssize_t got = read(fd, chunk, sizeof chunk);
        if (got <= 0) break;
        if (gL420xDiagStderr >= 0) (void)!write(gL420xDiagStderr, chunk, (size_t)got);
        for (ssize_t i = 0; i < got; ++i) {
            if (chunk[i] == '\n' || used + 1 >= sizeof line) {
                line[used] = 0;
                if (used) l420xDiagLong("err", line);
                used = 0;
                if (chunk[i] == '\n') continue;
            }
            line[used++] = chunk[i];
        }
    }
    return nullptr;
}
static void l420xDiagInstall(Gpu *gpu) {
    static bool installed;
    if (installed || !gpu) return;
    installed = true;
    gL420xDiagGpu = gpu;
    struct sigaction action = {};
    action.sa_sigaction = l420xDiagSignal;
    action.sa_flags = SA_SIGINFO;
    sigemptyset(&action.sa_mask);
    const int signals[] = {SIGABRT, SIGSEGV, SIGBUS, SIGILL, SIGTRAP, SIGFPE};
    for (int s : signals) sigaction(s, &action, nullptr);
    atexit([] {
        l420xDiagLine("exit() called");
        l420xDiagAnnotations();
        l420xDiagBacktrace("ex");
        usleep(400000);
    });
    int fds[2];
    if (!pipe(fds)) {
        gL420xDiagStderr = dup(2);
        dup2(fds[1], 2);
        close(fds[1]);
        pthread_attr_t attr;
        pthread_attr_init(&attr);
        pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
        pthread_t thread;
        pthread_create(&thread, &attr, l420xDiagStderrPump, (void *)(intptr_t)fds[0]);
        pthread_attr_destroy(&attr);
    }
    l420xDiagLine("diag armed");
}
'''


def patch_plugin_l420x_perf(plugin: Path):
    s = plugin.read_text()
    if 'LP_NUM_THREADS' in s:
        return
    anchor = '        setenv("TU_DARWIN_SERVICE", "AGXAccelerator", 1);\n'
    assert s.count(anchor) == 1, 'plugin TU_DARWIN_SERVICE anchor missing'
    inject = (
        '        // Kirin 9000C (4E A510 + 8P TaiShan V120): cap llvmpipe to 8 threads so all\n'
        '        // rasterizer workers run on fast P-cores instead of stalling at the tile barrier\n'
        '        // on slow A510 E-cores (override via boot-arg lp-threads=N).\n'
        '        {\n'
        '            char lpVal[16] = {};\n'
        '            if (bootArgValue("lp-threads=", lpVal, sizeof lpVal) && lpVal[0])\n'
        '                setenv("LP_NUM_THREADS", lpVal, 1);\n'
        '            else\n'
        '                setenv("LP_NUM_THREADS", "8", 0);\n'
        '        }\n'
    )
    s = s.replace(anchor, inject + anchor, 1)
    plugin.write_text(s)
    log('Patched NativeAdrenoMetalPlugin.mm with Kirin 9000C LP_NUM_THREADS P-core cap (removed l420x-diag overhead).')


def patch_plugin_crash_diag(plugin: Path):
    s = plugin.read_text()
    if 'l420x-diag' in s:
        return
    anchor = 'static unsigned gClientPort;\n'
    mark = '        gpu->mark(0x6800);\n'
    assert s.count(anchor) == 1, 'plugin gClientPort anchor missing'
    assert s.count(mark) == 1, 'plugin mark(0x6800) anchor missing'
    s = s.replace(anchor, L420X_PLUGIN_DIAG + anchor, 1)
    s = s.replace(mark, mark + '        l420xDiagInstall(gpu);\n', 1)
    plugin.write_text(s)
    log('Patched NativeAdrenoMetalPlugin.mm with l420x render-server crash/exit reporter.')


def verified_cdhash(path: Path) -> str:
    run(['codesign', '--verify', '--strict', path])
    detail = subprocess.run(['codesign', '--display', '--verbose=4', str(path)],
                            check=True, capture_output=True, text=True).stderr
    m = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.M)
    if not m:
        raise SystemExit(f'FATAL: no CDHash for {path}')
    return m[1]


def addon_cdhashes(addon_path: Path, work: Path) -> list[str]:
    data = addon_path.read_bytes()
    if data[:8] != b'NGPUADD2' or len(data) < 24 or struct.unpack_from('<Q', data, 16)[0] != len(data):
        raise SystemExit('FATAL: invalid NGPUADD2 blob')
    at, exes = 24, []
    for _ in range(struct.unpack_from('<I', data, 8)[0]):
        length, mode, size, packed = struct.unpack_from('<IIQQ', data, at)
        at += 24
        name = data[at:at + length - 1].decode()
        at += (length + 7) & ~7
        body = zlib.decompress(data[at:at + packed])
        at += (packed + 7) & ~7
        assert len(body) == size
        out = work / name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(body)
        out.chmod(mode & 0o777)
        if body[:4] in (b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe'):
            exes.append(out)
    assert at == len(data) and exes, 'FATAL: no Mach-O executables in addon'
    return sorted({verified_cdhash(e) for e in exes})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--unixnu', type=Path, required=True, help='Path to UniXNU root checkout')
    parser.add_argument('--llvm-cache', type=Path, default=Path.home() / '.cache/l420x-llvm-arm64e-v1')
    parser.add_argument('--pagesize', type=int, default=16384, choices=(4096, 16384))
    parser.add_argument('--out-addon', type=Path, required=True)
    parser.add_argument('--base-trustcache', type=Path, required=True)
    parser.add_argument('--out-trustcache', type=Path, required=True)
    args = parser.parse_args()

    uni = args.unixnu.resolve()
    pagesize = str(args.pagesize)
    os.environ['UNIXNU_PAGE_SIZE'] = pagesize
    sdk = capture(['xcrun', '--sdk', 'macosx', '--show-sdk-path'])

    # 1. Build or reuse minimal arm64e static LLVM
    llvm_dir = ensure_arm64e_llvm(args.llvm_cache.resolve(), sdk)

    # 2. Build arm64e Mesa lavapipe CPU Vulkan 1.4 ICD -> libvulkan_freedreno.dylib
    build_lavapipe(uni, llvm_dir, sdk)

    # 3. Ensure pinned metal2vulkan checkout & uniform pagesize in build-shader-cache-app.py
    translator = json.loads((uni / 'scripts/data/gpu-metal-vulkan-inputs.json').read_text())['translator']
    m2v_dir = uni / '.cache/gpu-reference/metal2vulkan'
    if not (m2v_dir / '.git').exists():
        m2v_dir.mkdir(parents=True, exist_ok=True)
        run(['git', 'init', '-q', m2v_dir])
        run(['git', '-C', m2v_dir, 'fetch', '--depth=1', translator.get('mirror', translator['repository']), translator['commit']])
        run(['git', '-C', m2v_dir, 'checkout', '--detach', 'FETCH_HEAD'])

    sc_builder = uni / 'drivers/AdrenoMetal/tools/build-shader-cache-app.py'
    if sc_builder.is_file():
        sc_txt = sc_builder.read_text()
        if "'--pagesize', '4096'" in sc_txt:
            sc_txt = sc_txt.replace("import argparse\n", "import argparse\nimport os\n", 1)
            sc_txt = sc_txt.replace("'--pagesize', '4096'", "'--pagesize', os.environ.get('UNIXNU_PAGE_SIZE', '16384')")
            sc_builder.write_text(sc_txt)

    patch_plugin_l420x_perf(uni / 'drivers/AdrenoMetal/NativeAdrenoMetalPlugin.mm')

    # 4. Build arm64e NativeAdrenoMetal.bundle (metal2vulkan Rust bridge + PAC rewrite + lavapipe dylib)
    run([sys.executable, uni / 'scripts/build-adreno-metal-plugin.py',
         '--target', 'macos27', '--no-replay', '--reuse-bridge', '--pagesize', pagesize], cwd=uni)

    plugin_dir = uni / 'build/adreno-metal-plugin-macos27'
    bundled_lvp = plugin_dir / 'NativeAdrenoMetal.bundle/Contents/MacOS/libvulkan_freedreno.dylib'
    audit_dylib_imports(bundled_lvp)

    # 5. Assemble complete macOS 27.3 desktop NGPUADD2 gpuaddon.bin & owner trustcache
    with tempfile.TemporaryDirectory(prefix='l420x-gpuaddon-') as td:
        work = Path(td)
        addon = work / '00-gpu.bin'
        env = dict(os.environ, ADRENO_PLUGIN_DIR=str(plugin_dir), UNIXNU_PAGE_SIZE=pagesize)
        run([sys.executable, uni / 'scripts/make-gpu-addon.py',
             '--publish', '--no-daemon', '--prefix', 'GPUBundles', addon], env=env, cwd=uni)

        def layer(name: str, *dir_pairs):
            nxt = work / f'{name}.bin'
            run([sys.executable, uni / 'scripts/addon-add-dir.py', addon, nxt, *dir_pairs], env=env, cwd=uni)
            return nxt

        # Layer apfs_boot_util bootshim
        shim_dir = work / 'bootshim'
        shim_dir.mkdir()
        shim_exe = shim_dir / 'apfs_boot_util'
        run(['xcrun', '--sdk', 'macosx', 'clang', '-target', 'arm64e-apple-macos27.0', '-isysroot', sdk,
             '-O2', '-Wall', '-Werror', uni / 'scripts/macos-boot-shims/apfs_boot_util.c', '-o', shim_exe])
        run(['codesign', '--force', '--sign', '-', '--pagesize', pagesize,
             '--identifier', 'org.unixnu.apfs_boot_util', shim_exe])
        addon = layer('01-bootshim', 'bootshim', shim_dir)

        # Layer standard UniXNU macOS 27.3 owner services
        for idx, (tool, out_sub, pairs_fn) in enumerate([
            ('absent-service/build.py', 'absent', lambda d: ('bin', d / 'bin')),
            ('music-bridge/build.py', 'music', lambda d: ('lib', d / 'lib', 'Library/LaunchAgents', d / 'agents')),
            ('ids-compat/build.py', 'ids', lambda d: ('lib', d / 'lib')),
            ('airdrop-compat/build.py', 'airdrop', lambda d: ('lib', d / 'lib')),
            ('corefp-helper/build.py', 'corefp', lambda d: ('bin', d / 'bin', 'Library/LaunchDaemons', d / 'daemons')),
            ('power-bridge/build.py', 'power', lambda d: ('bin', d / 'bin', 'Library/LaunchDaemons', d / 'daemons')),
        ], start=2):
            d = work / out_sub
            run([sys.executable, uni / 'scripts' / tool, d, 'macos27', '--pagesize', pagesize], env=env, cwd=uni)
            addon = layer(f'{idx:02d}-{out_sub}', *pairs_fn(d))

        # Layer .skipbuddy user template + WindowServer software cursor + AirPlay SW prefs + desktop jobs
        tmpl = work / 'user-template'
        tmpl.mkdir()
        (tmpl / '.skipbuddy').write_bytes(b'\n')

        prefs = work / 'prefs'
        prefs.mkdir()
        (prefs / 'com.apple.WindowServer.plist').write_bytes(plistlib.dumps({
            'CAUseSWCursor': True,
        }, fmt=plistlib.FMT_XML))
        (prefs / 'com.apple.universalaccess.plist').write_bytes(plistlib.dumps({
            'reduceTransparency': True,
            'reduceMotion': True,
        }, fmt=plistlib.FMT_XML))
        (prefs / 'com.apple.airplay.plist').write_bytes(plistlib.dumps({
            'AVConfBasedMirroringSenderAllowAllDevices': False,
            'AVConfBasedMirroringReceiverAllowAllDevices': False,
            'receiverSupports444': False,
        }, fmt=plistlib.FMT_XML))
        (prefs / 'com.apple.coremedia.plist').write_bytes(plistlib.dumps({
            'wirelessdisplay_enable_hw_acc': False,
            'wirelessdisplay_encoder_codec_type': 'avc1',
            'wirelessdisplay_encoder_input_pixel_format': '420f',
            'wirelessdisplay_writeback_pixel_format': '420f',
            'wirelessdisplay_encoderusage': 'facetime',
            'wirelessdisplay_encodermaxframes': 8,
        }, fmt=plistlib.FMT_XML))

        jobs = work / 'desktop-jobs'
        jobs.mkdir()
        (jobs / 'org.unixnu.spotlight-off.plist').write_bytes(plistlib.dumps({
            'Label': 'org.unixnu.spotlight-off',
            'RunAtLoad': True,
            'ProgramArguments': ['/bin/sh', '-c',
                '[ -f /private/var/db/.unixnu-spotlight-enable ] && exit 0; '
                'for i in 1 2 3 4 5; do /usr/bin/mdutil -a -i off >/dev/null 2>&1 && exit 0; /bin/sleep 2; done; exit 0'],
        }, fmt=plistlib.FMT_XML))
        (jobs / 'org.unixnu.l420x-perf-prefs.plist').write_bytes(plistlib.dumps({
            'Label': 'org.unixnu.l420x-perf-prefs',
            'RunAtLoad': True,
            'ProgramArguments': ['/bin/sh', '-c',
                '/usr/bin/defaults write /Library/Preferences/com.apple.universalaccess reduceTransparency -bool true >/dev/null 2>&1 || true; '
                '/usr/bin/defaults write /Library/Preferences/com.apple.universalaccess reduceMotion -bool true >/dev/null 2>&1 || true; '
                'for d in /Users/*; do [ -d "$d/Library/Preferences" ] || continue; u=$(basename "$d"); [ "$u" = "Shared" ] && continue; '
                'su - "$u" -c "/usr/bin/defaults write com.apple.universalaccess reduceTransparency -bool true; '
                '/usr/bin/defaults write com.apple.universalaccess reduceMotion -bool true; '
                '/usr/bin/defaults write com.apple.dock launchanim -bool false; '
                '/usr/bin/defaults write com.apple.dock mineffect -string scale; '
                '/usr/bin/defaults write com.apple.dock expose-animation-duration -float 0.0; '
                '/usr/bin/defaults write NSGlobalDomain NSAutomaticWindowAnimationsEnabled -bool false; '
                '/usr/bin/defaults write NSGlobalDomain NSWindowResizeTime -float 0.001" >/dev/null 2>&1 || true; done; exit 0'],
        }, fmt=plistlib.FMT_XML))
        (jobs / 'org.unixnu.securetoken-disable.plist').write_bytes(plistlib.dumps({
            'Label': 'org.unixnu.securetoken-disable',
            'RunAtLoad': True,
            'ProgramArguments': ['/bin/sh', '-c',
                'for i in 1 2 3 4 5 6 7 8 9 10; do u=$(/usr/bin/dscl . -list /Users UniqueID 2>/dev/null) && [ -n "$u" ] && break; /bin/sleep 2; done; '
                'printf "%s\\n" "$u" | while read -r n id; do [ "$id" -ge 500 ] 2>/dev/null || continue; '
                '/usr/bin/dscl . -append "/Users/$n" AuthenticationAuthority ";DisabledTags;SecureToken" >/dev/null 2>&1 || true; done; exit 0'],
        }, fmt=plistlib.FMT_XML))

        addon = layer('10-desktop-prefs',
                      'Library/User Template/Non_localized', tmpl,
                      'Library/Preferences', prefs,
                      'Library/LaunchDaemons', jobs)

        args.out_addon.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(addon, args.out_addon)

        # Verify every Mach-O CDHash in the final addon and append to trustcache
        hashes = addon_cdhashes(args.out_addon, work / 'verify-unpack')
        base_tc = args.base_trustcache.read_bytes()
        count = struct.unpack_from('<I', base_tc, 0)[0]
        offsets = list(struct.unpack_from(f'<{count}I', base_tc, 4)) + [len(base_tc)]
        known = set()
        for idx in range(count):
            mod = base_tc[offsets[idx]:offsets[idx + 1]]
            ver, _, entries = struct.unpack_from('<I16sI', mod, 0)
            stride = {0: 20, 1: 22, 2: 24}[ver]
            known.update(mod[24 + i * stride:44 + i * stride].hex() for i in range(entries))
        missing = sorted(set(hashes) - known)
        out_tc = work / 'owner-trust.bundle'
        if missing:
            run([sys.executable, uni / 'scripts/trust-append-module.py', args.base_trustcache, out_tc, *missing], cwd=uni)
        else:
            shutil.copyfile(args.base_trustcache, out_tc)
        args.out_trustcache.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(out_tc, args.out_trustcache)

    log(f'SUCCESS: {args.out_addon} ({args.out_addon.stat().st_size} B), '
        f'{args.out_trustcache} ({len(hashes)} verified addon Mach-O CDHashes)')


if __name__ == '__main__':
    main()
