"""TCP-to-Unix bridge that lives inside the executor's network namespace.

`bwrap --unshare-net` gives the executor a loopback with no route to the host,
so a TCP listener on the host is unreachable by design.  This process is the
one exception: it listens on the sandbox loopback and forwards bytes over an
AF_UNIX socket, which `bwrap` can bind into the namespace as a file.  It holds
no credential and parses no HTTP -- the credential proxy on the far side of
the socket does that.

If the bridge dies, the child dies with it: the child is started with
PR_SET_PDEATHSIG, so killing the sandboxed process (or the whole sandbox on a
step timeout) cannot leave the executor talking to a dead listener.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import os
import signal
import socket
import subprocess
import sys
import threading

CHUNK = 65536
BACKLOG = 64
# A step opens a handful of connections; the cap keeps a runaway executor
# from exhausting host threads and file descriptors.
MAX_CONNECTIONS = 64
SOCKET_TIMEOUT_S = 600.0


def _death_signal(parent_pid: int) -> None:
    """Ask the kernel to SIGKILL the child when this process dies."""
    if sys.platform != "linux":
        return
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        # prctl is variadic: pass five c_long arguments, not default c_int.
        libc.prctl(
            ctypes.c_long(1),  # PR_SET_PDEATHSIG
            ctypes.c_long(signal.SIGKILL),
            ctypes.c_long(0),
            ctypes.c_long(0),
            ctypes.c_long(0),
        )
        # The parent may already be gone before prctl took effect; the signal
        # fires only on a later death, so check the parent id once more.
        if os.getppid() != parent_pid:
            os._exit(1)
    except (OSError, AttributeError):
        pass


def _pump(source: socket.socket, destination: socket.socket) -> None:
    try:
        while True:
            data = source.recv(CHUNK)
            if not data:
                break
            destination.sendall(data)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            destination.shutdown(socket.SHUT_WR)


def _serve_connection(
    client: socket.socket, target: str, slots: threading.BoundedSemaphore
) -> None:
    upstream: socket.socket | None = None
    try:
        try:
            upstream = socket.socket(socket.AF_UNIX)
            upstream.settimeout(SOCKET_TIMEOUT_S)
            upstream.connect(target)
        except OSError:
            return
        reverse = threading.Thread(target=_pump, args=(client, upstream), daemon=True)
        reverse.start()
        _pump(upstream, client)
        reverse.join(timeout=1)
    finally:
        for item in (client, upstream):
            if item is not None:
                with contextlib.suppress(OSError):
                    item.close()
        slots.release()


def _serve(server: socket.socket, target: str) -> None:
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
    while True:
        try:
            client, _ = server.accept()
        except OSError:
            return
        if not slots.acquire(blocking=False):
            with contextlib.suppress(OSError):
                client.close()
            continue
        client.settimeout(SOCKET_TIMEOUT_S)
        try:
            threading.Thread(
                target=_serve_connection, args=(client, target, slots), daemon=True
            ).start()
        except RuntimeError:
            slots.release()
            with contextlib.suppress(OSError):
                client.close()


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--unix", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = list(args.command)
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("missing command after --")

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", args.port))
    server.listen(BACKLOG)

    parent_pid = os.getpid()
    child = subprocess.Popen(command, preexec_fn=lambda: _death_signal(parent_pid))
    threading.Thread(target=_serve, args=(server, args.unix), daemon=True).start()
    try:
        return child.wait()
    finally:
        server.close()


if __name__ == "__main__":
    raise SystemExit(main())
