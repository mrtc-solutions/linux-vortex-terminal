"""Minimal stdlib netns loopback -> Unix-socket relay for Profile C isolation.

Launched strictly inside ``unshare --user --map-root-user --net`` by
``backend/sandbox.py``. Brings up the isolated namespace's loopback device,
listens on an ephemeral ``127.0.0.1`` port inside the netns, forwards bytes to
the host-side ``ScopedEgressProxy`` Unix domain socket, drops ALL Linux
capabilities (``setpriv --no-new-privs --bounding-set=-all``), optionally wraps
with ``prlimit``, and execs the target tool with ``HTTP_PROXY`` / ``HTTPS_PROXY``
pinned to the local relay.

Because the network namespace has no external interfaces, direct connections to
the internet, LAN, cloud metadata, or host loopback are blocked by the kernel.
"""
from __future__ import annotations

import os
import select
import signal
import socket
import subprocess
import sys
import threading


def _bridge(client: socket.socket, unix_path: str, sem: threading.BoundedSemaphore) -> None:
    upstream: socket.socket | None = None
    try:
        client.settimeout(20.0)
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        upstream.settimeout(20.0)
        upstream.connect(unix_path)
        sockets = [client, upstream]
        total = 0
        max_bytes = 8 * 1024 * 1024
        while sockets:
            readable, _, errored = select.select(sockets, [], sockets, 20.0)
            if errored or not readable:
                break
            for src in readable:
                dst = upstream if src is client else client
                data = src.recv(16384)
                if not data:
                    return
                total += len(data)
                if total > max_bytes:
                    return
                dst.sendall(data)
    except OSError:
        pass
    finally:
        if upstream is not None:
            try:
                upstream.close()
            except OSError:
                pass
        try:
            client.close()
        except OSError:
            pass
        sem.release()


def _serve(listener: socket.socket, unix_path: str, stop: threading.Event) -> None:
    listener.settimeout(0.25)
    sem = threading.BoundedSemaphore(16)
    while not stop.is_set():
        try:
            conn, _ = listener.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        if not sem.acquire(blocking=False):
            try:
                conn.close()
            except OSError:
                pass
            continue
        threading.Thread(target=_bridge, args=(conn, unix_path, sem), daemon=True).start()


def main(argv: list[str]) -> int:
    if "--" not in argv:
        sys.stderr.write("netns_relay: missing -- separator\n")
        return 2
    sep = argv.index("--")
    opts = argv[:sep]
    cmd = argv[sep + 1 :]
    if not cmd:
        sys.stderr.write("netns_relay: empty target command\n")
        return 2

    unix_path = ""
    ip_bin = ""
    setpriv_bin = ""
    prlimit_args: list[str] = []
    i = 0
    while i < len(opts):
        flag = opts[i]
        if flag == "--socket" and i + 1 < len(opts):
            unix_path = opts[i + 1]
            i += 2
        elif flag == "--ip" and i + 1 < len(opts):
            ip_bin = opts[i + 1]
            i += 2
        elif flag == "--setpriv" and i + 1 < len(opts):
            setpriv_bin = opts[i + 1]
            i += 2
        elif flag == "--prlimit" and i + 5 < len(opts):
            prlimit_args = opts[i + 1 : i + 6]
            i += 6
        else:
            sys.stderr.write(f"netns_relay: invalid option {flag}\n")
            return 2

    if not unix_path or not ip_bin or not setpriv_bin:
        sys.stderr.write("netns_relay: --socket, --ip, and --setpriv are required\n")
        return 2

    # Bring up loopback inside the isolated network namespace only.
    res = subprocess.run(
        [ip_bin, "link", "set", "lo", "up"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=5,
        shell=False,
        close_fds=True,
    )
    if res.returncode != 0:
        sys.stderr.write(f"netns_relay: failed to bring up isolated lo: {res.stderr.strip()[:160]}\n")
        return 125

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    _, port = listener.getsockname()
    listener.listen(16)

    stop = threading.Event()
    server = threading.Thread(target=_serve, args=(listener, unix_path, stop), daemon=True)
    server.start()

    proxy_url = f"http://127.0.0.1:{port}"
    child_env = dict(os.environ)
    child_env.pop("ALL_PROXY", None)
    child_env.pop("all_proxy", None)
    child_env["HTTP_PROXY"] = proxy_url
    child_env["HTTPS_PROXY"] = proxy_url
    child_env["http_proxy"] = proxy_url
    child_env["https_proxy"] = proxy_url
    child_env["NO_PROXY"] = ""
    child_env["no_proxy"] = ""

    exec_argv = list(cmd)
    # Drop ALL Linux capabilities and set NO_NEW_PRIVS before execve().
    exec_argv = [
        setpriv_bin,
        "--no-new-privs",
        "--bounding-set=-all",
        "--inh-caps=-all",
        "--ambient-caps=-all",
        "--",
        *exec_argv,
    ]
    if prlimit_args:
        prlimit_bin, as_b, cpu_s, nofile, fsize = prlimit_args
        exec_argv = [
            prlimit_bin,
            f"--as={as_b}",
            f"--cpu={cpu_s}",
            f"--nofile={nofile}",
            f"--fsize={fsize}",
            "--",
            *exec_argv,
        ]

    # Fork so the parent stays alive solely to serve the netns loopback relay.
    proc = subprocess.Popen(
        exec_argv,
        env=child_env,
        shell=False,
        close_fds=True,
    )

    def _forward(signum: int, _frame: object) -> None:
        if proc.poll() is None:
            try:
                proc.send_signal(signum)
            except OSError:
                pass

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(sig, _forward)
        except (OSError, ValueError):
            pass

    try:
        rc = proc.wait()
    finally:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
        stop.set()
        try:
            listener.close()
        except OSError:
            pass
        server.join(timeout=1.0)
    return (128 + abs(rc)) if rc < 0 else rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
