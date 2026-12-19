#!/usr/bin/env python3
"""Send a command to cfwsh (the minimal shell server on the camera) and print its output."""
import socket
import sys

HOST = "192.168.191.1"
PORT = 2323


def run(command, host=HOST, port=PORT, timeout=20):
    sock = socket.create_connection((host, port), timeout=timeout)
    sock.sendall((command + "\nexit\n").encode())
    sock.settimeout(timeout)
    out = b""
    try:
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            out += chunk
    except socket.timeout:
        pass
    finally:
        sock.close()
    return out.decode("utf-8", "replace")


if __name__ == "__main__":
    host = HOST
    args = sys.argv[1:]
    if args and args[0] == "--host":
        host = args[1]
        args = args[2:]
    sys.stdout.write(run(" ".join(args) if args else sys.stdin.read(), host))
