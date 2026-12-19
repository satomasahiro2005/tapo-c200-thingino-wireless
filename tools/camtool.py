#!/usr/bin/env python3
"""Tapo C200 V5: tool for use from a Linux machine joined to the camera's AP.

Prerequisites
  * This machine is connected to the camera's AP (Tapo_Cam_XXXX) and is on
    192.168.191.0/24
  * factory_mode is enabled on the camera and TMPD (20002) is open
  * Run as root, because the TFTP listener uses privileged port 69

Usage
  sudo python3 camtool.py shell  "cat /proc/mtd"
  sudo python3 camtool.py pull   /dev/mtd13 flash.bin --timeout 900
  sudo python3 camtool.py push   mtd_flash /tmp/mtd_flash
"""
import argparse
import os
import pathlib
import socket
import struct
import sys
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import tmpd  # noqa: E402

BLOCK = 512


def local_ip_on_camera_net():
    for line in os.popen("ip -4 -o addr show").read().splitlines():
        for tok in line.split():
            if tok.startswith("192.168.191."):
                return tok.split("/")[0]
    raise SystemExit("no address in 192.168.191.0/24. Connect to the camera's AP first")


class TftpReceiver(threading.Thread):
    """Accept one WRQ from the camera and save the data to a file."""

    def __init__(self, bind, out, max_bytes=32 * 1024 * 1024, idle=30):
        super().__init__(daemon=True)
        self.bind, self.out, self.max_bytes, self.idle = bind, out, max_bytes, idle
        self.error = None
        self.count = 0
        self.ready = threading.Event()

    def run(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((self.bind, 69))
            listener.settimeout(self.idle)
            self.ready.set()
            while True:
                request, peer = listener.recvfrom(1500)
                if request[:2] != b"\x00\x02":
                    continue
                fields = request[2:].split(b"\0")
                if len(fields) < 2 or fields[1].lower() != b"octet":
                    continue
                break
            transfer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            transfer.bind((self.bind, 0))
            transfer.settimeout(5)
            expected = 1
            ack = struct.pack(">HH", 4, 0)
            transfer.sendto(ack, peer)
            stalls = 0
            with open(self.out, "wb") as fh:
                while True:
                    try:
                        packet, src = transfer.recvfrom(1024)
                    except socket.timeout:
                        # Missed a packet: resend the last ACK to prompt the peer to retransmit
                        stalls += 1
                        if stalls > 8:
                            raise TimeoutError(
                                "stalled at block %d (%d bytes received)" % (expected, self.count))
                        transfer.sendto(ack, peer)
                        continue
                    stalls = 0
                    if src != peer or len(packet) < 4 or packet[:2] != b"\x00\x03":
                        continue
                    block = struct.unpack(">H", packet[2:4])[0]
                    if block == expected:
                        chunk = packet[4:]
                        self.count += len(chunk)
                        if self.count > self.max_bytes:
                            raise ValueError("transfer too large")
                        fh.write(chunk)
                        ack = struct.pack(">HH", 4, block)
                        transfer.sendto(ack, peer)
                        expected = (expected + 1) & 0xFFFF
                        if len(chunk) < BLOCK:
                            break
                    elif block == (expected - 1) & 0xFFFF:
                        transfer.sendto(ack, peer)
            transfer.close()
        except Exception as exc:  # noqa: BLE001
            self.error = exc
            self.ready.set()
        finally:
            listener.close()


class TftpSender(threading.Thread):
    """Answer one RRQ from the camera and serve a file."""

    def __init__(self, bind, path, idle=30):
        super().__init__(daemon=True)
        self.bind, self.path, self.idle = bind, path, idle
        self.error = None
        self.sent = 0
        self.ready = threading.Event()

    def run(self):
        data = open(self.path, "rb").read()
        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((self.bind, 69))
            listener.settimeout(self.idle)
            self.ready.set()
            while True:
                request, peer = listener.recvfrom(1500)
                if request[:2] == b"\x00\x01":
                    break
            transfer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            transfer.bind((self.bind, 0))
            transfer.settimeout(10)
            block = 1
            while True:
                start = (block - 1) * BLOCK
                chunk = data[start:start + BLOCK]
                packet = struct.pack(">HH", 3, block & 0xFFFF) + chunk
                for _ in range(6):
                    transfer.sendto(packet, peer)
                    try:
                        ack, src = transfer.recvfrom(64)
                    except socket.timeout:
                        continue
                    if src == peer and ack[:2] == b"\x00\x04" and \
                            struct.unpack(">H", ack[2:4])[0] == (block & 0xFFFF):
                        break
                else:
                    raise TimeoutError("no ACK for block %d" % block)
                self.sent += len(chunk)
                if len(chunk) < BLOCK:
                    break
                block += 1
            transfer.close()
        except Exception as exc:  # noqa: BLE001
            self.error = exc
            self.ready.set()
        finally:
            listener.close()


def run_remote(command, host, secret, timeout, background=False):
    """Run a command on the camera.

    With background=True, ' &' is appended so the command is detached. The
    camera's tftp runs synchronously, so TMPD does not reply until the transfer
    finishes. Always detach for long transfers.
    """
    if background:
        command = command + " &"
    header, body, status = tmpd.send(tmpd.shell_payload(command, secret), host,
                                     timeout=timeout)
    if status != 0:
        raise SystemExit("TMPD status=%s (non-zero is a failure)  body=%s" % (status, body.hex()))
    return status


def cmd_shell(args):
    ip = local_ip_on_camera_net()
    out = pathlib.Path(args.out or "camtool-out.txt")
    rx = TftpReceiver(ip, out, idle=args.timeout)
    rx.start()
    rx.ready.wait(5)
    if rx.error:
        raise SystemExit("TFTP listen failed: %r (running as root?)" % rx.error)
    run_remote("%s >/tmp/.ct 2>&1;tftp -p -l /tmp/.ct -r o %s" % (args.command, ip),
               args.host, args.secret, args.timeout)
    rx.join(args.timeout)
    if rx.error:
        raise SystemExit("receive failed: %r" % rx.error)
    sys.stdout.write(out.read_text(errors="replace"))
    return 0


def fetch_once(ip, out, remote_cmd, host, secret, timeout):
    """Start the TFTP listener, then run the camera-side command detached."""
    rx = TftpReceiver(ip, out, idle=timeout)
    rx.start()
    rx.ready.wait(5)
    if rx.error:
        raise SystemExit("TFTP listen failed: %r (running as root?)" % rx.error)
    run_remote(remote_cmd, host, secret, 25, background=True)
    rx.join(timeout)
    if rx.is_alive():
        raise TimeoutError("receive did not finish (%d bytes)" % rx.count)
    if rx.error:
        raise rx.error
    return rx.count


def cmd_pull(args):
    ip = local_ip_on_camera_net()
    out = pathlib.Path(args.local)
    n = fetch_once(ip, out, "tftp -p -l %s -r f %s" % (args.remote, ip),
                   args.host, args.secret, args.timeout)
    print("saved:", out, n, "bytes")
    return 0


def cmd_dump(args):
    """Read the whole flash in 512KB pieces.

    Streaming 8MB in one go means a single dropped packet forces a full redo.
    With pieces, only the failed piece is retried.
    """
    ip = local_ip_on_camera_net()
    out = pathlib.Path(args.local)
    chunk = args.chunk
    total = args.size
    if total % chunk:
        raise SystemExit("size must be a multiple of chunk")
    blocks = chunk // 65536
    tmp = out.parent / (out.name + ".part")
    with out.open("wb") as dst:
        for i in range(total // chunk):
            skip = i * blocks
            cmd = ("dd if=%s bs=65536 skip=%d count=%d of=/tmp/.c 2>/dev/null"
                   ";tftp -p -l /tmp/.c -r f %s" % (args.node, skip, blocks, ip))
            for attempt in range(1, args.retries + 1):
                try:
                    n = fetch_once(ip, tmp, cmd, args.host, args.secret, args.timeout)
                    if n != chunk:
                        raise ValueError("only %d bytes arrived (expected %d)" % (n, chunk))
                    break
                except Exception as exc:  # noqa: BLE001
                    print("  0x%06x attempt %d failed: %s" % (i * chunk, attempt, exc))
                    if attempt == args.retries:
                        raise SystemExit("gave up at 0x%06x" % (i * chunk))
                    time.sleep(2)
            dst.write(tmp.read_bytes())
            print("  0x%06x / 0x%06x received" % ((i + 1) * chunk, total), flush=True)
    tmp.unlink(missing_ok=True)
    print("saved:", out, out.stat().st_size, "bytes")
    return 0


def cmd_push(args):
    ip = local_ip_on_camera_net()
    tx = TftpSender(ip, args.local, idle=args.timeout)
    tx.start()
    tx.ready.wait(5)
    if tx.error:
        raise SystemExit("TFTP listen failed: %r (running as root?)" % tx.error)
    run_remote("tftp -g -l %s -r f %s" % (args.remote, ip), args.host, args.secret, 25,
               background=True)
    deadline = time.time() + args.timeout
    while tx.is_alive() and time.time() < deadline:
        print("\r  sent %d bytes" % tx.sent, end="", flush=True)
        time.sleep(1)
    tx.join(5)
    print()
    if tx.error:
        raise SystemExit("send failed: %r" % tx.error)
    print("send complete:", tx.sent, "bytes ->", args.remote)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=tmpd.DEFAULT_HOST)
    ap.add_argument("--secret", default=tmpd.DEFAULT_SECRET)
    sub = ap.add_subparsers(dest="action", required=True)

    s = sub.add_parser("shell", help="run a command and capture its output")
    s.add_argument("command")
    s.add_argument("--out")
    s.add_argument("--timeout", type=int, default=60)
    s.set_defaults(func=cmd_shell)

    p = sub.add_parser("pull", help="fetch a file from the camera")
    p.add_argument("remote")
    p.add_argument("local")
    p.add_argument("--timeout", type=int, default=1200)
    p.set_defaults(func=cmd_pull)

    d = sub.add_parser("dump", help="read the whole flash in pieces")
    d.add_argument("local")
    d.add_argument("--node", default="/dev/mtd13", help="alias for the whole chip (default mtd13 'ld')")
    d.add_argument("--size", type=lambda s: int(s, 0), default=0x800000)
    d.add_argument("--chunk", type=lambda s: int(s, 0), default=0x80000)
    d.add_argument("--retries", type=int, default=4)
    d.add_argument("--timeout", type=int, default=120)
    d.set_defaults(func=cmd_dump)

    u = sub.add_parser("push", help="send a file to the camera")
    u.add_argument("local")
    u.add_argument("remote")
    u.add_argument("--timeout", type=int, default=1200)
    u.set_defaults(func=cmd_push)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
