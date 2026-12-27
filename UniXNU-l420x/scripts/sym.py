#!/usr/bin/env python3
import bisect
import shutil
import subprocess
import sys

KERNEL = "/home/icy/unixnu-out/l420x/ipados-17.7.11-21H461/l420x_bringup/tree/build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/mach.development.bcm2837.unstripped.noctf"
args = sys.argv[1:]
if args and args[0].startswith("/"):
    KERNEL = args.pop(0)
NM = shutil.which("llvm-nm") or "/opt/unixnu-linux/CommandLineTools/usr/bin/nm"
out = subprocess.check_output([NM, "-n", KERNEL], text=True, errors="ignore")
syms = []
for line in out.splitlines():
    p = line.split()
    if len(p) >= 3 and len(p[0]) >= 8:
        try:
            syms.append((int(p[0], 16), p[2]))
        except ValueError:
            pass
addrs = [p[0] for p in syms]
for arg in args:
    t = int(arg, 16)
    i = bisect.bisect_right(addrs, t) - 1
    if i >= 0:
        print(f"{hex(t)} -> {syms[i][1]} + {hex(t - syms[i][0])}")
