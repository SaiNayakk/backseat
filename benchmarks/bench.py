"""A/B benchmark: `python benchmarks/bench.py OLD_CHECKOUT NEW_CHECKOUT [startup client upload] [--seconds N]`.

Runs both checkouts alternately, so background load hits them equally, against a local stand-in
for the phone (the real agent's Flask app and an SFTP server) behind a proxy that adds RTT_MS of
network delay. Nothing leaves this machine and the real ~/.backseat is never read.
"""

import argparse
import io
import json
import os
import queue
import random
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

RTT_MS = 10
FILES, DIRS = 40, 5
HERE = Path(__file__).resolve()


# ── stand-in phone ─────────────────────────────────────────────────────────────

def delay_proxy(target: int) -> int:
    """Forward a local port to `target`, delivering each chunk RTT/2 late in each direction."""
    srv = socket.create_server(("127.0.0.1", 0), backlog=64)

    def pipe(src, dst):
        q: queue.Queue = queue.Queue()

        def deliver():
            while True:
                due, data = q.get()
                time.sleep(max(0.0, due - time.perf_counter()))
                try:
                    if not data:
                        dst.shutdown(socket.SHUT_WR)
                        return
                    dst.sendall(data)
                except OSError:
                    return

        threading.Thread(target=deliver, daemon=True).start()
        while True:
            try:
                data = src.recv(65536)
            except OSError:
                data = b""
            q.put((time.perf_counter() + RTT_MS / 2000, data))
            if not data:
                return

    def accept():
        while True:
            a, _ = srv.accept()
            b = socket.create_connection(("127.0.0.1", target))
            for s in (a, b):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=pipe, args=(a, b), daemon=True).start()
            threading.Thread(target=pipe, args=(b, a), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return srv.getsockname()[1]


def serve() -> None:
    import logging

    import paramiko
    from werkzeug.serving import make_server

    from backseat import agent

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    agent.SESSION_TOKEN, agent.paired = "bench", True
    # A fixed snapshot: this measures the laptop side, not this machine's process list.
    snap = {"cpu_percent": 12.5, "ram_percent": 61.0, "ram_used_mb": 4700, "ram_total_mb": 7700,
            "storage_percent": 40.0, "storage_used_gb": 44.1, "storage_total_gb": 110.3, "uptime_seconds": 1000,
            "processes": [{"pid": i, "name": "python", "cpu_percent": 1.0, "mem_percent": 2.0} for i in range(10)]}
    agent._system_snapshot = lambda: snap
    http = make_server("127.0.0.1", 0, agent.app, threaded=True)
    threading.Thread(target=http.serve_forever, daemon=True).start()

    # In memory, so this machine's disk and antivirus aren't what gets measured.
    tree: dict[str, io.BytesIO | None] = {"/": None}

    class Handle(paramiko.SFTPHandle):
        def close(self):
            pass  # keep the contents

        def stat(self):
            return attrs(self.readfile)

    def attrs(f):
        a = paramiko.SFTPAttributes()
        a.st_mode = 0o040755 if f is None else 0o100644
        a.st_size = 0 if f is None else len(f.getbuffer())
        return a

    class Files(paramiko.SFTPServerInterface):
        def canonicalize(self, path):
            return "/" if path == "." else path

        def stat(self, path):
            return attrs(tree[path]) if path in tree else paramiko.SFTP_NO_SUCH_FILE

        lstat = stat

        def mkdir(self, path, attr):
            if path in tree or (path.rpartition("/")[0] or "/") not in tree:
                return paramiko.SFTP_FAILURE
            tree[path] = None
            return paramiko.SFTP_OK

        def open(self, path, flags, attr):
            if path.rpartition("/")[0] not in tree:
                return paramiko.SFTP_NO_SUCH_FILE
            if flags & os.O_WRONLY:
                tree[path] = io.BytesIO()
            h = Handle(flags)
            h.readfile = h.writefile = tree[path]
            return h

    class Auth(paramiko.ServerInterface):
        def check_auth_password(self, username, password):
            return paramiko.AUTH_SUCCESSFUL

        def check_channel_request(self, kind, chanid):
            return paramiko.OPEN_SUCCEEDED

    key = paramiko.RSAKey.generate(2048)
    ssh = socket.create_server(("127.0.0.1", 0))

    def sessions():
        while True:
            sock, _ = ssh.accept()
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            t = paramiko.Transport(sock)
            t.add_server_key(key)
            t.set_subsystem_handler("sftp", paramiko.SFTPServer, Files)
            t.start_server(event=threading.Event(), server=Auth())

    threading.Thread(target=sessions, daemon=True).start()
    ports = {"http": delay_proxy(http.server_port), "ssh": delay_proxy(ssh.getsockname()[1])}
    print(json.dumps(ports), flush=True)
    threading.Event().wait()  # until the driver kills it


# ── worker: imports the checkout on its PYTHONPATH once, then does one measurement per input line

def child(scenario: str) -> None:
    import backseat

    assert Path(backseat.__file__).resolve().is_relative_to(Path(os.environ["BENCH_SRC"]).resolve())
    from backseat.config import PhoneConnection

    ports = json.loads(os.environ["BENCH_PORTS"])
    conn = PhoneConnection(name="p", ip="127.0.0.1", port=ports["http"], ssh_port=ports["ssh"], user="u",
                           auth_method="password", agent_token="bench")
    src = Path(os.environ["BENCH_FILES"])
    if scenario == "client":
        from backseat import health

        def work():  # what one `backseat status` refresh does
            health.get_health(conn)
            health.get_tunnel_status(conn)
            health.list_apps(conn)
    else:
        from backseat.ssh import SSHClient

        client = SSHClient(conn, password="x")
        client.connect()

        def work():
            assert len(client.upload(src, remote)) == FILES

    checked = False
    for _ in sys.stdin:
        remote = f"/up{random.getrandbits(48):x}"
        wall, cpu = time.perf_counter(), time.process_time()
        work()
        print(json.dumps([(time.perf_counter() - wall) * 1000, (time.process_time() - cpu) * 1000]), flush=True)
        if scenario == "upload" and not checked:  # once per worker, outside the timed part
            sftp = client._client.open_sftp()
            for f in (f for f in src.rglob("*") if f.is_file()):
                with sftp.open(f"{remote}/{f.relative_to(src).as_posix()}") as got:
                    assert got.read() == f.read_bytes(), f
            checked = True


# ── driver ─────────────────────────────────────────────────────────────────────

def cpu_ms(proc) -> float:
    """CPU time of a finished child (less sensitive to other load than wall time)."""
    if sys.platform != "win32":
        return float("nan")
    import ctypes
    from ctypes import wintypes

    ft = [wintypes.FILETIME() for _ in range(4)]
    ctypes.windll.kernel32.GetProcessTimes(wintypes.HANDLE(int(proc._handle)), *map(ctypes.byref, ft))
    return sum((t.dwHighDateTime << 32 | t.dwLowDateTime) / 10_000 for t in ft[2:])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("old")
    ap.add_argument("new")
    ap.add_argument("scenarios", nargs="*", default=[])
    ap.add_argument("--seconds", type=float, default=18, help="time budget per scenario")
    args = ap.parse_args()
    srcs = [str(Path(p).resolve()) for p in (args.old, args.new)]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        t = Path(tmp)
        for i in range(FILES):
            f = t / "src" / f"d{i % DIRS}" / "nested" / f"f{i}.txt"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(os.urandom(2048))
        (t / ".backseat").mkdir()
        (t / ".backseat" / "config.json").write_text('{"connections": [], "commands": []}')
        env = {**os.environ, "HOME": tmp, "USERPROFILE": tmp, "BENCH_FILES": str(t / "src"), "PYTHONIOENCODING": "utf-8"}
        srv = subprocess.Popen([sys.executable, str(HERE), "--serve"],
                               stdout=subprocess.PIPE, text=True, env={**env, "PYTHONPATH": srcs[0]})
        env["BENCH_PORTS"] = srv.stdout.readline().strip()
        workers: list = []

        def startup(i):
            w = time.perf_counter()
            p = subprocess.Popen([sys.executable, "-m", "backseat", "list"], cwd=tmp, stdout=subprocess.DEVNULL,
                                 env={**env, "PYTHONPATH": srcs[i]})
            assert p.wait(60) == 0
            return (time.perf_counter() - w) * 1000, cpu_ms(p)

        def measure(i):
            workers[i].stdin.write("go\n")
            workers[i].stdin.flush()
            line = workers[i].stdout.readline()
            if not line:
                sys.exit(f"worker for {srcs[i]} died, exit code {workers[i].wait(10)}")
            return json.loads(line)

        try:
            for sc in args.scenarios or ["startup", "client", "upload"]:
                sample = startup if sc == "startup" else measure
                if sc != "startup":
                    workers[:] = [
                        subprocess.Popen([sys.executable, str(HERE), "--child", sc], cwd=tmp, text=True,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         env={**env, "PYTHONPATH": src, "BENCH_SRC": src})
                        for src in srcs
                    ]
                for i in (0, 1):
                    sample(i)  # warm-up, not counted
                res: list[list] = [[], []]
                end = time.time() + args.seconds
                n = 0
                while (time.time() < end and n < 40) or n < 3:
                    for i in (0, 1) if n % 2 == 0 else (1, 0):
                        res[i].append(sample(i))
                    n += 1
                for w in workers:
                    w.stdin.close()
                    assert w.wait(30) == 0
                workers.clear()
                line = f"{sc:8} n={n:<3}"
                for k, unit in enumerate(("wall", "cpu")):
                    a, b = (statistics.median(r[k] for r in x) for x in res)
                    lo = [min(r[k] for r in x) for x in res]
                    line += (f" | {unit} {a:7.0f} -> {b:6.0f} ms, saved {a - b:6.0f} ({a / max(b, .1):4.1f}x)"
                             f" [best {lo[0]:.0f} -> {lo[1]:.0f}]")
                print(line, flush=True)
        finally:
            for p in (*workers, srv):
                p.kill()
                p.wait(10)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--serve"]:
        serve()
    elif sys.argv[1:2] == ["--child"]:
        child(sys.argv[2])
    else:
        main()
