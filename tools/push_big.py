#!/usr/bin/env python3
"""Send a large file to the camera's /tmp in pieces and verify it with CRC32.

TMPD is not used; commands go through the already-running cfwsh (2323).
The camera's tftp runs synchronously, so the camera fetches one piece at a
time, appends it to the destination file, and deletes the piece.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import camtool
import rsh

CHUNK = 512 * 1024


def main():
    local = sys.argv[1]
    remote = sys.argv[2] if len(sys.argv) > 2 else "/tmp/img.bin"
    data = open(local, "rb").read()
    ip = camtool.local_ip_on_camera_net()
    total = (len(data) + CHUNK - 1) // CHUNK
    print("sending %s (%d bytes) in %d pieces to %s (local %s)"
          % (local, len(data), total, remote, ip))

    rsh.run("rm -f %s /tmp/.chunk" % remote, timeout=20)

    tmpdir = "/tmp/pushchunks"
    os.makedirs(tmpdir, exist_ok=True)

    for i in range(total):
        part = data[i * CHUNK:(i + 1) * CHUNK]
        path = os.path.join(tmpdir, "c%03d" % i)
        with open(path, "wb") as f:
            f.write(part)

        for attempt in range(1, 5):
            tx = camtool.TftpSender(ip, path, idle=40)
            tx.start()
            tx.ready.wait(5)
            if tx.error:
                raise SystemExit("TFTP listen failed: %r (running as root?)" % tx.error)
            out = rsh.run("tftp -g -l /tmp/.chunk -r f %s && cat /tmp/.chunk >> %s"
                          " && rm -f /tmp/.chunk && echo CHUNKOK" % (ip, remote),
                          timeout=120)
            tx.join(5)
            if "CHUNKOK" in out:
                break
            print("  piece %d/%d failed (attempt %d): %s" % (i + 1, total, attempt, out.strip()[-120:]))
            rsh.run("rm -f /tmp/.chunk", timeout=20)
            time.sleep(1)
        else:
            raise SystemExit("could not send piece %d" % (i + 1))

        got = rsh.run("ls -l %s" % remote, timeout=20)
        print("  %d/%d  %s" % (i + 1, total, got.strip().splitlines()[-1][:90]))
        os.remove(path)

    print("transfer complete. Verifying CRC32")
    out = rsh.run("/tmp/mtdwrite --crc32 %s" % remote, timeout=180)
    print(out.strip()[-300:])
    import zlib
    print("local value: %d bytes crc32=%08x" % (len(data), zlib.crc32(data) & 0xffffffff))


if __name__ == "__main__":
    main()
