"""Local disposable Kvrocks cluster. Requires Python 3.9+ and a kvrocks binary."""

import argparse
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from garnet_scale import Conn
from kvrocks_scale import now, ok, slot

RANGES = [(0, 5460), (5461, 10922), (10923, 16383)]


def check(actual, expected):
    if actual != expected:
        raise RuntimeError((actual, expected))


def wait_for(test):
    for _ in range(300):
        if test():
            return
        time.sleep(0.1)
    raise TimeoutError("cluster state")


def run(binary, base, procs, clients):
    ports = []
    for i in range(6):
        d = base / str(i)
        d.mkdir()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        ports.append(port)
        conf = d / "kvrocks.conf"
        conf.write_text(f"""bind 127.0.0.1
port {port}
dir {d}
workers 2
cluster-enabled yes
persist-cluster-nodes-enabled yes
rocksdb.block_cache_size 32
rocksdb.write_buffer_size 8
""")
        with (d / "output").open("w") as log:
            p = subprocess.Popen([str(binary), "-c", str(conf)], stdout=log, stderr=log)
        procs.append(p)
        for _ in range(200):
            if p.poll() is not None:
                raise RuntimeError((d / "output").read_text()[-500:])
            try:
                c = Conn(port)
                break
            except OSError:
                time.sleep(0.05)
        else:
            raise TimeoutError("startup")
        clients.append(c)
        check(c.cmd("PING"), "PONG")
    ids = [ch * 40 for ch in "abcdef"]
    lines = []
    for i, c in enumerate(clients):
        ok(c, "CLUSTERX", "SETNODEID", ids[i])
        role = (
            f"master - {RANGES[i][0]}-{RANGES[i][1]}"
            if i < 3
            else f"slave {ids[i - 3]}"
        )
        lines.append(f"{ids[i]} 127.0.0.1 {ports[i]} {role}")
    for c in clients:
        ok(c, "CLUSTERX", "SETNODES", "\n".join(lines), 1)
        check(str(c.cmd("CLUSTERX", "VERSION")), "1")
    for c in clients[3:]:
        wait_for(
            lambda c=c: (
                "master_link_status:up" in c.cmd("INFO", "replication").replace(" ", "")
            )
        )
        ok(c, "READONLY")
    for i, (lo, hi) in enumerate(RANGES):
        tag = next(f"1:UID:{n}" for n in range(1000) if lo <= slot(f"1:UID:{n}") <= hi)
        keys = ["{" + tag + "}:F_" + str(n) for n in (1234, 1235)]
        primary, replica = clients[i], clients[i + 3]
        vals = ["demo", "85"]
        deadlines = [now() + 60000, now() + 120000]
        for k, v, end in zip(keys, vals, deadlines):
            check(primary.cmd("CLUSTER", "KEYSLOT", k), slot(tag))
            ok(primary, "SET", k, v, "PXAT", end)
        check(primary.cmd("MGET", *keys), vals)
        wait_for(
            lambda replica=replica, keys=keys, vals=vals: (
                replica.cmd("MGET", *keys) == vals
            )
        )
        check([replica.cmd("PEXPIRETIME", k) for k in keys], deadlines)
        check(
            clients[(i + 1) % 3].cmd("GET", keys[0]),
            f"MOVED {slot(tag)} 127.0.0.1:{ports[i]}",
        )
        print(i + 1, tag, slot(tag), "MGET, replica values, deadlines and MOVED OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    processes = []
    connections = []
    with tempfile.TemporaryDirectory() as directory:
        try:
            run(
                parser.parse_args().binary.resolve(),
                Path(directory),
                processes,
                connections,
            )
        finally:
            for client in connections:
                client.close()
            for proc in reversed(processes):
                if proc.poll() is None:
                    proc.terminate()
            for proc in processes:
                proc.wait(30)
