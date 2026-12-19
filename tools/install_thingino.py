#!/usr/bin/env python3
"""Write thingino to a stock Tapo C200 V5 that has a root shell (cfwsh) running.

Steps:
  1. push the mtdwrite binary to the camera
  2. push the image to /tmp/img.bin and compare its CRC32 with the local copy
  3. find the stock monitor and main processes (they are killed so that
     mtdwrite can take over the watchdog)
  4. run mtdwrite over the whole-flash node (/dev/mtd13, the stock "ld"
     partition, 8MB)
Nothing is written unless --go is given.

Why --noverify=0x1b0000:0x200 is passed to mtdwrite:
  The stock kernel replaces reads of the first 512 bytes of the rootfs
  (0x1b0000) with a copy that was decrypted at boot
  (mtdpart.c ENCRYPT_ROOTFS_HEADER). A read-back of that range therefore never
  matches what was written; the "mismatch" is an artifact of the read path,
  not a failed write (writes do not go through the substitution). That range
  alone is excluded from verification. The block is not written ahead of the
  rest: if the camera rebooted before the whole image was written, it would
  come up with the stock u-boot and a damaged rootfs and could not be recovered.

Writing starts with the boot region (thingino's u-boot, which is the lifeline
for SD-card recovery).
"""
import os
import re
import subprocess
import sys
import zlib

DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIR)

import rsh  # noqa: E402

IMG = os.environ.get("TG_IMAGE", DIR + "/thingino_master_full.bin")
NODE = "/dev/mtd13"            # stock "ld" (whole 8MB)


def run(cmd, timeout=600):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    return (r.stdout + r.stderr).rstrip()


def main():
    go = "--go" in sys.argv

    print("=== [1/4] Push mtdwrite")
    print(run("python3 %s/camtool.py push %s/mtdwrite /tmp/mtdwrite --timeout 300" % (DIR, DIR))[-200:])
    print(rsh.run("chmod 755 /tmp/mtdwrite; /tmp/mtdwrite 2>&1 | head -4", timeout=40))

    print("\n=== [2/4] Push the image and verify its CRC")
    have = rsh.run("ls -l /tmp/img.bin 2>/dev/null", timeout=20)
    want = zlib.crc32(open(IMG, "rb").read()) & 0xFFFFFFFF
    got = rsh.run("/tmp/mtdwrite --crc32 /tmp/img.bin 2>&1", timeout=240) if "img.bin" in have else ""
    if ("%08x" % want) not in got:
        print(run("python3 %s/push_big.py %s /tmp/img.bin" % (DIR, IMG), timeout=1800)[-400:])
        got = rsh.run("/tmp/mtdwrite --crc32 /tmp/img.bin", timeout=240)
    print("camera side:", got.strip()[-60:])
    print("local      : crc32=%08x" % want)
    if ("%08x" % want) not in got:
        sys.exit("CRC mismatch. Not writing")

    print("\n=== [3/4] Find the watchdog-feeding processes")
    ps = rsh.run("ps", timeout=60)
    pids = []
    for name in ("/bin/monitor", "/bin/main"):
        for line in ps.splitlines():
            if name in line and "grep" not in line:
                m = re.search(r"(\d+)", line)
                if m:
                    pids.append((name, m.group(1)))
                break
    for n, p in pids:
        print("  %s -> pid %s" % (n, p))
    if len(pids) != 2:
        sys.exit("could not find both monitor and main. Not writing")
    killargs = " ".join("--kill=%s" % p for _, p in pids)

    cmd = ("/tmp/mtdwrite --detach --watchdog %s --retries=4 --noverify=0x1b0000:0x200 "
           "--range=0x0:0x50000 --range=0x50000:0x7b0000 "
           "--reset-by-watchdog /tmp/img.bin %s > /tmp/wr.log 2>&1" % (killargs, NODE))
    print("\n=== [4/4] Write")
    print(cmd)
    if not go:
        print("(--go not given, not running)")
        return
    print(rsh.run(cmd + "; sleep 4; head -12 /tmp/wr.log", timeout=120))
    print("\nWrite started.")


if __name__ == "__main__":
    main()
